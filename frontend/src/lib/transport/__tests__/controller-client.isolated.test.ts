import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import hostWire from '../../../../../tests/fixtures/host-api-v3-wire.json';
import { decodeControllerStatus } from '../../types/protocol';
import type { ManagedTxState } from '../../runtime/tx-controller/managed-state';

const key = 'a'.repeat(64);
const grant = { controller_key: key, generation: 4, ttl_ms: 6000, heartbeat_ms: 2000 };
const status = { protocol_version: 1, mode: 'remote', state: 'held', generation: 4 };

function response(body: unknown, code = 200): Response {
  return new Response(JSON.stringify(body), { status: code });
}

function api(adopted: Record<string, unknown> = grant) {
  return vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === 'POST') return response(adopted, 201);
    return response(status);
  });
}

describe('controller protocol v1 client', () => {
  beforeEach(() => { vi.resetModules(); vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

  it('acquires a local session with the browser POST and runs the primary heartbeat', async () => {
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') return response(grant, 201);
      return response({ ...status, mode: 'local' });
    });
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    let now = 0;
    const client = new ControllerClient(() => now);
    await client.prepare();
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
    expect(JSON.parse(fetcher.mock.calls[1][1]!.body as string)).toEqual({ kind: 'browser' });
    expect(client.remote).toBe(false);
    expect(client.protocols()).toEqual([`rigplane-controller-v1.${key}`]);
    expect(client.headers()).toEqual({ 'X-RigPlane-Controller': key });
    const send = vi.fn();
    client.controlOpened(send);
    expect(client.active).toBe(true);
    expect(send).toHaveBeenCalledWith({ type: 'controller_heartbeat' });
    client.acknowledge({ type: 'controller_heartbeat', generation: grant.generation });
    now = 2000;
    await vi.advanceTimersByTimeAsync(2000);
    expect(send).toHaveBeenCalledTimes(2);
    await client.release();
    expect(fetcher.mock.calls.at(-1)?.[1]).toMatchObject({
      method: 'DELETE', headers: { 'X-RigPlane-Controller': key }, redirect: 'error',
    });
    expect(JSON.stringify(client)).not.toContain(key);
  });

  it.each([
    { error: 'remote_disabled', code: 403 },
    { error: 'not_found', code: 404 },
  ])('stays sessionless without error UI when an older core refuses the local POST (%s)', async (refusal) => {
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') return response({ error: refusal.error }, refusal.code);
      return response({ ...status, mode: 'local' });
    });
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await expect(client.prepare()).resolves.toBeUndefined();
    expect(client.remote).toBe(false);
    expect(client.active).toBe(true);
    expect(client.protocols()).toEqual([]);
    expect(client.headers()).toEqual({});
    const send = vi.fn();
    client.controlOpened(send);
    await vi.advanceTimersByTimeAsync(8000);
    expect(send).not.toHaveBeenCalled();
    await client.release();
    expect(fetcher.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false);
  });

  it('silently re-acquires a fresh local session after loss and fences the expired epoch', async () => {
    let generation = 4;
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        generation += 1;
        return response({ ...grant, generation }, 201);
      }
      return response({ ...status, mode: 'local' });
    });
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    let now = 0;
    const client = new ControllerClient(() => now);
    await client.prepare();
    const send = vi.fn();
    client.controlOpened(send);
    const stale = client.epoch;
    const lost = vi.fn(() => expect(client.headers()).toEqual({}));
    client.onLoss(lost);
    now = 8000;
    await vi.advanceTimersByTimeAsync(2000);
    expect(lost).toHaveBeenCalledOnce();
    expect(client.active).toBe(false);
    expect(client.headers()).toEqual({});
    await client.prepare();
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(2);
    expect(client.protocols()).toEqual([`rigplane-controller-v1.${key}`]);
    expect(client.valid(stale)).toBe(false);
    expect(client.valid(client.epoch)).toBe(true);
  });

  it('adopts the native held grant before treating it as busy, without heartbeat or shared DELETE', async () => {
    const fetcher = api({ ...grant, controller_role: 'auxiliary' });
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await client.prepare();
    expect(client.role).toBe('auxiliary');
    expect(client.active).toBe(true);
    await client.waitForPrimary();
    const send = vi.fn();
    client.controlOpened(send);
    await vi.advanceTimersByTimeAsync(10000);
    expect(send).not.toHaveBeenCalled();
    expect(client.protocols()).toEqual([`rigplane-controller-v1.${key}`]);
    expect(client.headers()).toEqual({ 'X-RigPlane-Controller': key });
    expect(JSON.stringify(client)).not.toContain(key);
    await client.release();
    expect(fetcher.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false);
    await client.prepare();
    expect(client.role).toBe('auxiliary');
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(2);
    expect(fetcher.mock.calls.every(([url]) => !url.includes(key))).toBe(true);
  });

  it('serializes acquire and waits for its primary before child attachment', async () => {
    const fetcher = api();
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await Promise.all([client.prepare(), client.prepare()]);
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(JSON.parse(fetcher.mock.calls[1][1]!.body as string)).toEqual({ kind: 'browser' });
    expect(client.role).toBe('primary');
    expect(client.active).toBe(false);
    let attached = false;
    const child = client.waitForPrimary().then(() => { attached = true; });
    await Promise.resolve();
    expect(attached).toBe(false);
    const send = vi.fn();
    client.controlOpened(send);
    await child;
    expect(client.active).toBe(true);
    expect(send).toHaveBeenCalledWith({ type: 'controller_heartbeat' });
    await client.release();
    expect(fetcher.mock.calls.at(-1)?.[1]).toMatchObject({
      method: 'DELETE', headers: { 'X-RigPlane-Controller': key }, redirect: 'error',
    });
  });

  it('carries the current key on force-off and refuses remote latch or TOT before HTTP', async () => {
    const fetcher = api({ ...grant, controller_role: 'auxiliary' });
    vi.stubGlobal('fetch', fetcher);
    const { controllerClient } = await import('../controller-client');
    const { ManagedTransmitClient } = await import('../managed-transmit-client');
    await controllerClient.prepare();
    const managed = new ManagedTransmitClient();
    await expect(managed.command('transmit_on')).rejects.toMatchObject({ code: 'controller_local_required' });
    await expect(managed.setTot(30)).rejects.toMatchObject({ code: 'controller_local_required' });
    expect(fetcher).toHaveBeenCalledTimes(2);
    fetcher.mockImplementationOnce(async () => response({}, 202));
    await expect(managed.command('force_off')).resolves.toBe('accepted');
    expect(fetcher.mock.calls.at(-1)?.[1]).toMatchObject({
      method: 'POST', redirect: 'error',
      headers: { 'X-RigPlane-Controller': key, 'content-type': 'application/json' },
      body: JSON.stringify({ operation: 'force_off' }),
    });
    await controllerClient.release();
  });

  it.each(([
    { 'X-RIGPLANE-CONTROLLER': 'stale', 'Content-Type': 'application/json' },
    [['X-RIGPLANE-CONTROLLER', 'stale'], ['Content-Type', 'application/json']],
    new Headers({ 'X-RIGPLANE-CONTROLLER': 'stale', 'Content-Type': 'application/json' }),
  ] satisfies HeadersInit[]).map((headers) => ({ headers })))(
    'replaces a stale credential and preserves caller headers ($headers)', async ({ headers }) => {
      const fetcher = api({ ...grant, controller_role: 'auxiliary' });
      vi.stubGlobal('fetch', fetcher);
      const { ControllerClient } = await import('../controller-client');
      const client = new ControllerClient();
      await client.prepare();
      const reply = response({ ok: true });
      fetcher.mockResolvedValueOnce(reply);
      const init: RequestInit = { method: 'POST', headers, body: '{}' };
      expect(await client.request('/api/v1/eibi/fetch', init)).toBe(reply);
      expect(fetcher).toHaveBeenCalledTimes(3);
      expect(fetcher.mock.calls[2]).toEqual(['/api/v1/eibi/fetch', {
        ...init, headers: { 'content-type': 'application/json', 'X-RigPlane-Controller': key },
      }]);
      expect(new Headers(headers).get('X-RigPlane-Controller')).toBe('stale');
      await client.release();
    },
  );

  it.each(['POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS', 'post'])(
    'never recovers or retries a refused non-GET request (%s)', async method => {
      const fetcher = api();
      vi.stubGlobal('fetch', fetcher);
      const { ControllerClient, ControllerClientError } = await import('../controller-client');
      const client = new ControllerClient();
      await client.prepare();
      const epoch = client.epoch;
      client.onReauth(() => client.controlOpened(vi.fn()));
      fetcher.mockResolvedValueOnce(response({ error: 'controller_invalid' }, 403));
      const operation = client.request('/api/v1/example', { method });
      await expect(operation).rejects.toBeInstanceOf(ControllerClientError);
      await expect(operation).rejects.toMatchObject({ code: 'controller_invalid' });
      expect(fetcher).toHaveBeenCalledTimes(3);
      expect(client.epoch).toBe(epoch);
      await client.release();
    },
  );

  it.each([undefined, 'GET', 'get'])('retries a refused GET only once (%s)', async method => {
    const attempts: string[] = [];
    let claims = 0;
    const freshKey = 'b'.repeat(64);
    vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
      if (path === '/api/v1/controller') {
        if (init?.method === 'POST') {
          claims += 1;
          return response({ ...grant, controller_key: claims === 1 ? key : freshKey }, 201);
        }
        return response(status);
      }
      attempts.push(new Headers(init?.headers).get('X-RigPlane-Controller')!);
      return response({ error: 'controller_invalid' }, 403);
    }));
    const { ControllerClient, ControllerClientError } = await import('../controller-client');
    const client = new ControllerClient();
    await client.prepare();
    client.onReauth(() => client.controlOpened(vi.fn()));
    const operation = client.request('/api/v1/example', { method });
    await expect(operation).rejects.toBeInstanceOf(ControllerClientError);
    expect(attempts).toEqual([key, freshKey]);
    expect(claims).toBe(2);
    await client.release();
  });

  it('never replays transmit_on after expiry and completed reauthentication retires the gesture', async () => {
    const freshKey = 'b'.repeat(64);
    const onRequests: string[] = [];
    let claims = 0;
    let radioOn = false;
    vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
      if (path === '/api/v1/controller') {
        if (init?.method === 'POST') {
          claims += 1;
          return response({ ...grant, controller_key: claims === 1 ? key : freshKey,
            generation: grant.generation + claims - 1 }, 201);
        }
        return response({ ...status, mode: 'local' });
      }
      const credential = new Headers(init?.headers).get('X-RigPlane-Controller')!;
      if (path === '/api/v1/managed-transmit/command') {
        expect(JSON.parse(init!.body as string)).toEqual({ operation: 'transmit_on' });
        onRequests.push(credential);
        if (credential === key) return response({ error: 'controller_invalid' }, 403);
        radioOn = true;
        return response({}, 202);
      }
      return credential === key ? response({ error: 'controller_invalid' }, 403) : response({});
    }));
    const { controllerClient } = await import('../controller-client');
    const { ManagedTransmitClient } = await import('../managed-transmit-client');
    const { ManagedTxController } = await import('../../runtime/tx-controller/managed-controller');
    await controllerClient.prepare();
    controllerClient.controlOpened(vi.fn());
    const state: ManagedTxState = {
      phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none', fault: null, faultDetail: null,
      fresh: true, releaseRequired: false, configuredSeconds: 180, remainingMs: null, lastOperation: null,
    };
    const managed = new ManagedTransmitClient();
    const startAudio = vi.fn(async () => null);
    const stopAudio = vi.fn();
    const tx = new ManagedTxController({
      snapshot: () => state, refresh: async () => {}, invalidate: vi.fn(),
      sendPtt: async () => 'accepted', submit: operation => managed.command(operation),
      setTot: async () => {}, startAudio, stopLocalAudio: stopAudio, onAudioDied: () => () => {},
    });
    const retired = vi.fn(() => { void tx.releaseSession(); });
    const offReauth = controllerClient.onReauth(retired);
    try {
      tx.transmitOn();
      await vi.waitFor(() => expect(onRequests).toEqual([key]));
      const read = controllerClient.request('/api/v1/managed-transmit');
      await vi.waitFor(() => expect(retired).toHaveBeenCalledOnce());
      expect(claims).toBe(2);
      controllerClient.controlOpened(vi.fn());
      expect((await read).ok).toBe(true);
      await vi.advanceTimersByTimeAsync(0);
      expect(controllerClient.headers()).toEqual({ 'X-RigPlane-Controller': freshKey });
      expect(startAudio).toHaveBeenCalledOnce();
      expect(stopAudio).toHaveBeenCalledOnce();
      expect(onRequests).toEqual([key]);
      expect(radioOn).toBe(false);
    } finally {
      offReauth(); tx.dispose(); await controllerClient.release();
    }
  });

  // Producer equality is pinned by test_controller_documents and
  // test_controller_remote_loss_documents in tests/test_host_api_v3_wire_contract.py.
  it.each([
    hostWire.controllerStatus, hostWire.controllerStatusApiChannel,
    hostWire.controllerStatusRemoteIdle, hostWire.controllerStatusRemoteHeld,
  ])('decodes the producer ControllerStatus replay document (%j)', document => {
    expect(decodeControllerStatus(JSON.parse(JSON.stringify(document)))).toEqual(document);
  });

  it.each([
    null, [], 'held', {},
    ...Object.keys(hostWire.controllerStatusRemoteHeld).map(field => ({
      ...hostWire.controllerStatusRemoteHeld, [field]: undefined,
    })),
    ...[
      { protocol_version: 2 }, { mode: 'other' }, { ptt_style: 'other' }, { state: false },
      { generation: '2' }, { generation: NaN }, { generation: -1 },
      { generation: Number.MAX_SAFE_INTEGER + 1 }, { ttl_ms: 0 },
      { heartbeat_ms: 1.5 }, { remaining_ms: -1 },
    ].map(delta => ({ ...hostWire.controllerStatusRemoteHeld, ...delta })),
  ])('rejects a malformed ControllerStatus (%j)', document => {
    expect(decodeControllerStatus(document)).toBeNull();
  });

  it.each([
    null, [], {}, { ...hostWire.controllerStatusRemoteHeld, generation: '4' },
    { ...hostWire.controllerStatusRemoteHeld, generation: 4, state: false },
    { ...hostWire.controllerStatusRemoteHeld, generation: 4, ttl_ms: undefined },
  ])('reclaims rather than trusting a malformed remote recovery status (%j)', async document => {
    const fetcher = api();
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await client.prepare();
    client.controlOpened(vi.fn());
    client.onReauth(() => client.controlOpened(vi.fn()));
    fetcher.mockResolvedValueOnce(response(document));
    expect(await client.recover({}, client.epoch, vi.fn())).toBe(true);
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(2);
    await client.release();
  });

  it('retains the grant when the decoded remote status proves the same held generation', async () => {
    const fetcher = api();
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await client.prepare();
    client.controlOpened(vi.fn());
    const epoch = client.epoch;
    fetcher.mockResolvedValueOnce(response({ ...hostWire.controllerStatusRemoteHeld,
      generation: grant.generation }));
    expect(await client.recover({}, epoch, vi.fn())).toBe(true);
    expect(client.epoch).toBe(epoch);
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
    await client.release();
  });

  // MOR-5837: the exclusive grant must not be dropped for a re-claim because the
  // station could not answer — a re-claim that then fails loses the grant and
  // reports a loss that did not happen.
  it.each([
    { flavour: 'a 503', refuse: () => response({}, 503) },
    { flavour: 'no answer at all', refuse: () => Promise.reject(new TypeError('Failed to fetch')) },
  ])('keeps the grant when the probe gets $flavour', async ({ refuse }) => {
    const fetcher = api();
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await client.prepare();
    client.controlOpened(vi.fn());
    const epoch = client.epoch;
    // fetch() always answers with a promise, value or failure.
    fetcher.mockImplementationOnce(() => Promise.resolve().then(refuse));
    expect(await client.recover({}, epoch, vi.fn())).toBe('inconclusive');
    expect(client.epoch).toBe(epoch);
    expect(client.protocols()).toEqual([`rigplane-controller-v1.${key}`]);
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
    await client.release();
  });

  // MOR-5837: the station's reply can be cut off after its headers. A 200
  // whose body cannot be read says nothing about the grant. Read as "another
  // grant holds the session" it sent a healthy remote session to a re-claim
  // the station answers `controller_busy`, which closed the working primary.
  it('keeps the grant on a 200 whose body cannot be read — no verdict, no re-claim, no report', async () => {
    const fetcher = api();
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await client.prepare();
    client.controlOpened(vi.fn());
    client.onReauth(() => client.controlOpened(vi.fn()));
    const epoch = client.epoch;
    const report = vi.fn();
    const lost = vi.fn();
    client.onLoss(lost);
    fetcher.mockResolvedValueOnce(new Response(new ReadableStream({
      start(stream) { stream.error(new TypeError('network error')); },
    }), { status: 200 }));
    expect(await client.recover({}, epoch, report)).toBe('inconclusive');
    expect(report).not.toHaveBeenCalled();
    expect(lost).not.toHaveBeenCalled();
    expect(client.epoch).toBe(epoch);
    expect(client.headers()).toEqual({ 'X-RigPlane-Controller': key });
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
    await client.release();
  });

  it('expires on missing primary acknowledgements and fences before notifying consumers', async () => {
    vi.stubGlobal('fetch', api());
    const { ControllerClient } = await import('../controller-client');
    let now = 0;
    const client = new ControllerClient(() => now);
    await client.prepare();
    const old = client.epoch;
    const send = vi.fn();
    client.controlOpened(send);
    const lost = vi.fn(() => expect(client.current(old)).toBe(false));
    client.onLoss(lost);
    now = 2000;
    await vi.advanceTimersByTimeAsync(2000);
    client.acknowledge({ type: 'controller_heartbeat', generation: 4 });
    now = 7999;
    await vi.advanceTimersByTimeAsync(2000);
    expect(lost).not.toHaveBeenCalled();
    now = 8000;
    await vi.advanceTimersByTimeAsync(2000);
    expect(lost).toHaveBeenCalledOnce();
    expect(client.active).toBe(false);
    expect(client.headers()).toEqual({});
    const sends = send.mock.calls.length;
    await vi.advanceTimersByTimeAsync(10000);
    expect(send).toHaveBeenCalledTimes(sends);
  });

  it('reports actual POST busy without a lease even when anonymous GET says held', async () => {
    const fetcher = vi.fn(async (_url, init?: RequestInit) =>
      init?.method === 'POST' ? response({ error: 'controller_busy' }, 409) : response(status));
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await expect(client.prepare()).rejects.toMatchObject({ code: 'controller_busy' });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(client.active).toBe(false);
    expect(client.headers()).toEqual({});
  });

  it.each([
    { controller_role: 'observer' }, { controller_key: 'bad' },
    { generation: -1 }, { generation: true }, { ttl_ms: 0 }, { heartbeat_ms: 1999 },
  ])('refuses malformed grant %j without attachment', async (delta) => {
    vi.stubGlobal('fetch', api({ ...grant, ...delta }));
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await expect(client.prepare()).rejects.toMatchObject({ code: 'controller_invalid' });
    expect(client.active).toBe(false);
    expect(client.headers()).toEqual({});
  });

  it('refuses unsupported status instead of falling back to unrestricted control', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ ...status, protocol_version: 2 })));
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    await expect(client.prepare()).rejects.toMatchObject({ code: 'controller_unsupported' });
    expect(client.active).toBe(false);
  });

  it('cannot publish a late acquire response after loss; a deliberate fresh prepare works', async () => {
    let finish!: (value: Response) => void;
    const delayed = new Promise<Response>((resolve) => { finish = resolve; });
    const fetcher = api();
    fetcher.mockImplementationOnce(async () => response(status)).mockImplementationOnce(() => delayed);
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    const pending = client.prepare();
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
    client.lose();
    finish(response(grant, 201));
    await expect(pending).rejects.toMatchObject({ code: 'controller_lost' });
    expect(client.headers()).toEqual({});
    await client.prepare();
    expect(client.protocols()).toEqual([`rigplane-controller-v1.${key}`]);
  });

  // MOR-4646: the load-time session request may fail in a way that can pass
  // (no answer, a timeout, a 5xx in the station's place). The page goes on
  // sessionless and the client's own heartbeat tick asks again, until one
  // request succeeds or the client is disposed.
  it('asks the failed load-time session request again on the next heartbeat tick (MOR-4646)', async () => {
    let posts = 0;
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts += 1;
        if (posts === 1) throw new TypeError('Failed to fetch');
        return response(grant, 201);
      }
      return response({ ...status, mode: 'local' });
    });
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    client.setLateSessionGate(() => true);
    await client.prepare();
    expect(posts).toBe(1);
    expect(client.session).toBe(false);
    expect(client.active).toBe(true); // the page goes on, sessionless, as today
    const reauth = vi.fn();
    client.onReauth(reauth);
    await vi.advanceTimersByTimeAsync(2000);
    expect(posts).toBe(2);
    expect(client.session).toBe(true);
    expect(client.headers()).toEqual({ 'X-RigPlane-Controller': key });
    expect(client.protocols()).toEqual([`rigplane-controller-v1.${key}`]);
    // The channels that opened sessionless re-attach with the fresh key.
    expect(reauth).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(4000);
    expect(posts).toBe(2); // the retry ended with the session
    await client.release();
    expect(fetcher.mock.calls.at(-1)?.[1]).toMatchObject({
      method: 'DELETE', headers: { 'X-RigPlane-Controller': key }, redirect: 'error',
    });
  });

  it.each([
    { flavour: 'no answer', fail: () => Promise.reject(new TypeError('Failed to fetch')) },
    { flavour: 'a 503 in the station\'s place', fail: () => Promise.resolve(response({}, 503)) },
    { flavour: 'the session limit', fail: () => Promise.resolve(response({ error: 'controller_session_limit' }, 429)) },
  ])('keeps asking once per tick while the failure can pass ($flavour)', async ({ fail }) => {
    let posts = 0;
    const fetcher = vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts += 1;
        return posts <= 3 ? fail() : Promise.resolve(response(grant, 201));
      }
      return Promise.resolve(response({ ...status, mode: 'local' }));
    });
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    client.setLateSessionGate(() => true);
    await client.prepare();
    await vi.advanceTimersByTimeAsync(4000);
    expect(posts).toBe(3);
    expect(client.session).toBe(false);
    expect(client.active).toBe(true); // still no refusal, no delay for the user
    await vi.advanceTimersByTimeAsync(2000);
    expect(client.session).toBe(true);
    expect(posts).toBe(4);
    expect(client.headers()).toEqual({ 'X-RigPlane-Controller': key });
    await client.release();
  });

  it.each([
    { error: 'controller_busy', code: 403 },
    { error: 'remote_disabled', code: 403 },
    { error: 'controller_invalid', code: 401 },
  ])('never retries a real refusal ($error $code); the page stays sessionless as today', async (refusal) => {
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) =>
      init?.method === 'POST' ? response({ error: refusal.error }, refusal.code)
        : response({ ...status, mode: 'local' }));
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    client.setLateSessionGate(() => true);
    await client.prepare();
    expect(client.session).toBe(false);
    expect(client.active).toBe(true);
    await vi.advanceTimersByTimeAsync(20000);
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
    await client.release();
    expect(fetcher.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false);
  });

  it('a refusal that arrives on a later request ends the asking as well', async () => {
    let posts = 0;
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method !== 'POST') return response({ ...status, mode: 'local' });
      posts += 1;
      return posts === 1 ? response({}, 503) : response({ error: 'remote_disabled' }, 403);
    }));
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    client.setLateSessionGate(() => true);
    await client.prepare();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(posts).toBe(2);
    expect([client.session, client.active]).toEqual([false, true]);
  });

  it('drops the request on its way when the client is disposed', async () => {
    const signals: AbortSignal[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method !== 'POST') return response({ ...status, mode: 'local' });
      if (init.signal) signals.push(init.signal);
      return signals.length === 0 ? response({}, 503) : new Promise<Response>(() => {});
    }));
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    client.setLateSessionGate(() => true);
    await client.prepare();
    await vi.advanceTimersByTimeAsync(2000);
    expect(signals.map((signal) => signal.aborted)).toEqual([false]);
    await client.release();
    expect(signals.map((signal) => signal.aborted)).toEqual([true]);
  });

  it('stops asking once the client is disposed', async () => {
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') throw new TypeError('Failed to fetch');
      return response({ ...status, mode: 'local' });
    });
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    client.setLateSessionGate(() => true);
    await client.prepare();
    await vi.advanceTimersByTimeAsync(4000);
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(3);
    await client.release();
    await vi.advanceTimersByTimeAsync(20000);
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(3);
    expect(fetcher.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false);
  });

  it('carries the late session token on a lock taken after the retry, never before it (MOR-4646)', async () => {
    let posts = 0;
    const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === '/api/v1/controller') {
        if (init?.method === 'POST') {
          posts += 1;
          if (posts === 1) throw new TypeError('Failed to fetch');
          return response(grant, 201);
        }
        return response({ ...status, mode: 'local' });
      }
      return response({}, 202);
    });
    vi.stubGlobal('fetch', fetcher);
    const { controllerClient } = await import('../controller-client');
    const { ManagedTransmitClient } = await import('../managed-transmit-client');
    controllerClient.setLateSessionGate(() => true);
    await controllerClient.prepare();
    expect(controllerClient.session).toBe(false);
    const managed = new ManagedTransmitClient();
    // A lock taken while sessionless goes out without a token, as today.
    await expect(managed.command('transmit_on')).resolves.toBe('accepted');
    expect(new Headers(fetcher.mock.calls.at(-1)?.[1]?.headers).get('X-RigPlane-Controller')).toBeNull();
    await vi.advanceTimersByTimeAsync(2000);
    expect(controllerClient.session).toBe(true);
    // A lock taken after the late session carries its token from then on.
    await expect(managed.command('transmit_on')).resolves.toBe('accepted');
    expect(new Headers(fetcher.mock.calls.at(-1)?.[1]?.headers).get('X-RigPlane-Controller')).toBe(key);
    await controllerClient.release();
  });

  it('the owed request changes nothing on the page until its grant is here', async () => {
    let land!: (value: Response) => void;
    const calls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
      calls.push(init?.method ?? 'GET');
      if (init?.method !== 'POST') return response({ ...status, mode: 'local' });
      if (calls.filter((method) => method === 'POST').length === 1) return response({}, 503);
      return new Promise<Response>((resolve) => { land = resolve; });
    }));
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    client.setLateSessionGate(() => true);
    await client.prepare();
    const epoch = client.epoch;
    const changed = vi.fn();
    client.onChange(changed);
    await vi.advanceTimersByTimeAsync(2000);
    expect(calls).toEqual(['GET', 'POST', 'GET', 'POST']);
    expect(changed).not.toHaveBeenCalled();
    expect([client.remote, client.active, client.current(epoch)]).toEqual([false, true, true]);
    land(response(grant, 201));
    await vi.advanceTimersByTimeAsync(0);
    expect(client.session).toBe(true);
    await client.release();
  });

  it('never ends the native controller\'s session when its shared grant lands on a transmission', async () => {
    let posts = 0;
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method !== 'POST') return response({ ...status, mode: 'local' });
      posts += 1;
      return posts === 1 ? response({}, 503) : response({ ...grant, controller_role: 'auxiliary' }, 201);
    });
    vi.stubGlobal('fetch', fetcher);
    const { ControllerClient } = await import('../controller-client');
    const client = new ControllerClient();
    client.setLateSessionGate(() => true);
    await client.prepare();
    client.setLateSessionGate(() => posts !== 2);
    await vi.advanceTimersByTimeAsync(2000);
    expect(posts).toBe(2);
    expect(client.session).toBe(false);
    expect(fetcher.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false);
    await client.release();
  });
});

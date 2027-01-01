/**
 * Pool: `isolated` (MOR-1272). This file mocks `svelte` (`vi.mock('svelte',
 * …)`) to stand in for the component context that `managed-app-host.ts`
 * reads through `getContext`/`setContext`. Under `isolate: false` a sibling
 * fast-pool file that imports `panel-adapters` → `managed-app-host` (e.g.
 * `pbt-if-shift-terminal-outcome-retention.isolated.test.ts`) caches `managed-app-host`
 * bound to the REAL `svelte`; this file's mock then never rebinds the
 * cached module, `provideManagedAppTxHost` calls the real `getContext`
 * outside a component, and every test fails with `lifecycle_outside_component`
 * (MOR-2549). Isolating the file gives `vi.mock` a fresh module registry.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ControlSessionTransition } from '$lib/transport/ws-client';
import type { ManagedTxDependencies } from '../managed-controller';
import type { ManagedTxState } from '../managed-state';
import { getAudioState, setTxError } from '../../../stores/audio.svelte';
import { managedTransmitSnapshot, receiveManagedTransmitSnapshot } from '$lib/stores/managed-transmit.svelte';

type SessionHandler = (session: ControlSessionTransition) => void;
const h = vi.hoisted(() => ({
  contexts: new Map<unknown, unknown>(), factory: vi.fn(), session: undefined as SessionHandler | undefined,
  lifecycle: undefined as (() => void) | undefined, barrier: undefined as (() => Promise<void>) | undefined,
  offSession: vi.fn(), offLifecycle: vi.fn(), offBarrier: vi.fn(), offAudio: vi.fn(), disposeBrowser: vi.fn(),
  refresh: vi.fn(async () => {}), invalidate: vi.fn(), clearClaim: vi.fn(),
  sendPtt: vi.fn<(operation: 'ptt_on' | 'ptt_off') => Promise<'accepted' | 'rejected'>>(async () => 'accepted'),
  submit: vi.fn<(operation: 'transmit_on' | 'force_off') => Promise<'accepted' | 'rejected'>>(async () => 'accepted'),
  setTot: vi.fn<(configuredSeconds: number | null) => Promise<void>>(async () => {}),
  startAudio: vi.fn(async () => null), stopAudio: vi.fn(),
  state: null as unknown as ManagedTxState, audioDied: undefined as (() => void) | undefined,
  presentationTick: undefined as (() => void) | undefined, offPresentationTick: vi.fn(),
}));
vi.mock('svelte', () => ({
  getContext: (key: unknown) => h.contexts.get(key),
  setContext: (key: unknown, value: unknown) => { h.contexts.set(key, value); return value; },
}));
vi.mock('../browser-dependencies', () => ({ createManagedBrowserDependencies: h.factory }));
import { getManagedAppTxController, provideManagedAppTxHost } from '../managed-app-host';

const idle = (): ManagedTxState => ({
  phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none', fault: null, faultDetail: null,
  fresh: true, releaseRequired: false, configuredSeconds: 180,
  remainingMs: null, lastOperation: null,
});
const keyed = (intent: 'momentary' | 'latched'): ManagedTxState => ({
  ...idle(), phase: 'active', intent, radioTx: 'on', txRisk: 'confirmed-on',
  releaseRequired: true, remainingMs: 150_000,
  lastOperation: intent === 'momentary' ? 'ptt_on' : 'transmit_on',
});
const bindings = () => ({
  registerPreDisconnectBarrier: (barrier: () => Promise<void>) => { h.barrier = barrier; return h.offBarrier; },
  lifecycleReleaseSource: (release: () => void) => { h.lifecycle = release; return h.offLifecycle; },
});
const flush = async () => { await Promise.resolve(); await Promise.resolve(); };

beforeEach(() => {
  h.contexts.clear(); h.session = undefined; h.lifecycle = undefined; h.barrier = undefined; h.audioDied = undefined;
  h.presentationTick = undefined;
  h.state = idle();
  for (const mock of [h.factory, h.offSession, h.offLifecycle, h.offBarrier, h.offAudio,
    h.disposeBrowser, h.refresh, h.invalidate, h.clearClaim, h.sendPtt, h.submit, h.setTot, h.offPresentationTick,
    h.startAudio, h.stopAudio]) mock.mockReset();
  h.refresh.mockResolvedValue(undefined);
  h.sendPtt.mockReset().mockImplementation(async (operation) => {
    h.state = operation === 'ptt_on' ? keyed('momentary') : idle();
    return 'accepted';
  });
  h.submit.mockReset().mockImplementation(async (operation) => {
    h.state = operation === 'transmit_on' ? keyed('latched') : idle();
    return 'accepted';
  });
  h.startAudio.mockResolvedValue(null);
  h.setTot.mockResolvedValue(undefined);
  h.factory.mockImplementation(() => {
    const dependencies: ManagedTxDependencies = {
      snapshot: () => h.state, refresh: h.refresh, invalidate: h.invalidate, clearClaim: h.clearClaim,
      sendPtt: h.sendPtt, submit: h.submit, setTot: h.setTot, startAudio: h.startAudio,
      stopLocalAudio: h.stopAudio,
      onAudioDied: (handler) => { h.audioDied = handler; return h.offAudio; },
      onPresentationTick: (handler) => { h.presentationTick = handler; return h.offPresentationTick; },
    };
    return {
      dependencies,
      subscribeSession: (handler: SessionHandler) => { h.session = handler; return h.offSession; },
      dispose: h.disposeBrowser,
    };
  });
});

describe('managed App TX host', () => {
  it('provides one frozen App-root owner with stable identity', () => {
    expect(() => getManagedAppTxController()).toThrow(/not provided/);
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();
    expect(h.factory).toHaveBeenCalledTimes(1);
    expect(Object.keys(facade).sort()).toEqual(['forceOff', 'pttOff', 'pttOn', 'setTot', 'snapshot', 'subscribe', 'transmitOn']);
    expect(Object.keys(host).sort()).toEqual(['dispose', 'refreshAuthority', 'release']);
    expect(Object.isFrozen(facade)).toBe(true);
    expect(getManagedAppTxController()).toBe(facade);
    expect(() => provideManagedAppTxHost(bindings())).toThrow(/already provided/);
    expect(h.factory).toHaveBeenCalledTimes(1);
  });

  it('registers one lifecycle owner, refreshes on connect, and unregisters exactly once', async () => {
    const host = provideManagedAppTxHost(bindings());
    expect([h.session, h.lifecycle, h.barrier].every(Boolean)).toBe(true);
    host.refreshAuthority(3);
    h.session!({ state: 'connected', epoch: 4 });
    await flush();
    expect(h.refresh).toHaveBeenCalledTimes(1);
    host.dispose(); host.dispose();
    await flush();
    expect([h.offBarrier, h.offSession, h.offLifecycle, h.offAudio, h.disposeBrowser]
      .map((mock) => mock.mock.calls.length)).toEqual([1, 1, 1, 1, 1]);
  });

  it('coalesces disconnect, lifecycle, and barrier release without replaying ON', async () => {
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();
    facade.pttOn();
    await flush();
    expect(h.sendPtt).toHaveBeenCalledExactlyOnceWith('ptt_on');
    h.session!({ state: 'disconnected', epoch: 5 });
    h.lifecycle!();
    await h.barrier!();
    await flush();
    expect(h.sendPtt.mock.calls.map(([operation]) => operation)).toEqual(['ptt_on', 'ptt_off']);
    expect(h.stopAudio).toHaveBeenCalledTimes(1);
    expect(h.submit).not.toHaveBeenCalled();
    host.dispose();
  });

  it.each(['lifecycle', 'pre-disconnect', 'session-close', 'dispose'] as const)(
    '%s preserves another client\'s latched TRANSMIT', async (release) => {
    h.state = { ...idle(), phase: 'active', intent: 'latched', radioTx: 'on', releaseRequired: true };
    const host = provideManagedAppTxHost(bindings());
    if (release === 'lifecycle') h.lifecycle!();
    if (release === 'pre-disconnect') await h.barrier!();
    if (release === 'session-close') h.session!({ state: 'disconnected', epoch: 5 });
    if (release === 'dispose') host.dispose();
    await flush();
    host.dispose();
    await flush();
    expect(h.submit).not.toHaveBeenCalled();
    expect(h.sendPtt).not.toHaveBeenCalled();
    expect(h.startAudio).not.toHaveBeenCalled();
    expect(h.stopAudio).not.toHaveBeenCalled();
  });

  it.each(['lifecycle', 'pre-disconnect', 'session-close', 'dispose'] as const)(
    '%s preserves this browser\'s admitted TRANSMIT while cleaning local audio', async (release) => {
    const host = provideManagedAppTxHost(bindings());
    getManagedAppTxController().transmitOn();
    await vi.waitFor(() => expect(h.submit).toHaveBeenCalledWith('transmit_on'));
    h.state = { ...idle(), phase: 'active', intent: 'latched', radioTx: 'on', releaseRequired: true };
    host.refreshAuthority(3);
    await flush();
    if (release === 'lifecycle') h.lifecycle!();
    if (release === 'pre-disconnect') await h.barrier!();
    if (release === 'session-close') h.session!({ state: 'disconnected', epoch: 5 });
    if (release === 'dispose') host.dispose();
    await flush();
    host.dispose();
    await flush();
    expect(h.submit.mock.calls.map(([operation]) => operation)).toEqual(['transmit_on']);
    expect(h.sendPtt).not.toHaveBeenCalled();
    expect(h.stopAudio).toHaveBeenCalledTimes(1);
  });

  it('releases session PTT over WS before submitting latched TRANSMIT over HTTP', async () => {
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();
    facade.pttOn();
    await vi.waitFor(() => expect(h.sendPtt).toHaveBeenCalledExactlyOnceWith('ptt_on'));
    facade.transmitOn();
    await vi.waitFor(() => expect(h.submit).toHaveBeenCalledExactlyOnceWith('transmit_on'));
    expect(h.sendPtt.mock.calls.map(([operation]) => operation)).toEqual(['ptt_on', 'ptt_off']);
    expect(h.sendPtt.mock.invocationCallOrder[1]).toBeLessThan(h.submit.mock.invocationCallOrder[0]!);
    host.dispose();
    await flush();
    expect(h.submit).toHaveBeenCalledExactlyOnceWith('transmit_on');
    expect(h.sendPtt.mock.calls.map(([operation]) => operation)).toEqual(['ptt_on', 'ptt_off']);
    expect(h.stopAudio).toHaveBeenCalledTimes(1);
  });

  it('makes disposed callbacks and facade actions inert', async () => {
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();
    host.dispose();
    await flush();
    const counts = [h.refresh, h.sendPtt, h.submit, h.setTot, h.startAudio]
      .map((mock) => mock.mock.calls.length);
    h.session!({ state: 'connected', epoch: 6 }); h.lifecycle!(); await h.barrier!();
    facade.pttOn(); facade.pttOff(); facade.transmitOn(); facade.forceOff();
    await facade.setTot(240); host.refreshAuthority(3);
    await flush();
    expect([h.refresh, h.sendPtt, h.submit, h.setTot, h.startAudio]
      .map((mock) => mock.mock.calls.length)).toEqual(counts);
  });

  // MOR-5457: the retained claim clears on an intentional disconnect
  // (the pre-disconnect barrier) and on a radio change (a generation
  // change while fresh), but not on a generation change that arrives
  // through a stale reconnect gap.
  it('clears the retained claim on the disconnect barrier and on a fresh radio change only', async () => {
    const host = provideManagedAppTxHost(bindings());
    await h.barrier!();
    expect(h.clearClaim).toHaveBeenCalledTimes(1);

    h.state = { ...idle(), fresh: false, radioTx: 'unknown' };
    h.session!({ state: 'disconnected', epoch: 5 });
    await flush();
    h.clearClaim.mockClear();
    host.refreshAuthority(3);
    await flush();
    expect(h.clearClaim).not.toHaveBeenCalled();

    h.state = idle();
    h.session!({ state: 'connected', epoch: 6 });
    await flush();
    h.clearClaim.mockClear();
    host.refreshAuthority(5);
    await flush();
    expect(h.clearClaim).toHaveBeenCalledTimes(1);
    host.dispose();
  });

  it('invalidates immediately across provider and control-session boundaries', async () => {
    const host = provideManagedAppTxHost(bindings());
    host.refreshAuthority(3);
    expect(h.invalidate).toHaveBeenCalledTimes(1);
    expect(h.refresh).not.toHaveBeenCalled();

    h.session!({ state: 'connected', epoch: 4 });
    await flush();
    expect(h.invalidate).toHaveBeenCalledTimes(2);
    expect(h.refresh).toHaveBeenCalledTimes(1);

    host.refreshAuthority(3);
    await flush();
    expect(h.invalidate).toHaveBeenCalledTimes(2);
    expect(h.refresh).toHaveBeenCalledTimes(2);

    host.refreshAuthority(5);
    await flush();
    expect(h.invalidate).toHaveBeenCalledTimes(3);
    expect(h.refresh).toHaveBeenCalledTimes(3);

    h.session!({ state: 'connected', epoch: 6 });
    await flush();
    expect(h.invalidate).toHaveBeenCalledTimes(4);
    expect(h.refresh).toHaveBeenCalledTimes(4);
    host.dispose();
  });

  it('keeps every authority refresh while an unchanged projection notifies nobody (MOR-2551)', async () => {
    h.refresh.mockImplementation(async () => { h.state = { ...h.state }; });
    const host = provideManagedAppTxHost(bindings());
    const seen: ManagedTxState[] = [];
    getManagedAppTxController().subscribe((state) => seen.push(state));
    host.refreshAuthority(3);
    h.session!({ state: 'connected', epoch: 4 });
    await flush();

    for (let push = 0; push < 3; push += 1) {
      host.refreshAuthority(3);
      await flush();
    }

    expect(h.refresh).toHaveBeenCalledTimes(4);
    expect(seen).toEqual([]);
    host.dispose();
    await flush();
  });

  it('dispatches one explicit TRANSMIT intent while a background refresh is pending', async () => {
    let resolveRefresh!: () => void;
    h.refresh.mockImplementationOnce(() => new Promise<void>((resolve) => { resolveRefresh = resolve; }));
    h.submit.mockResolvedValueOnce('rejected');
    const host = provideManagedAppTxHost(bindings());
    host.refreshAuthority(3);
    h.session!({ state: 'connected', epoch: 4 });
    await flush();

    expect(h.refresh).toHaveBeenCalledTimes(1);
    expect(h.submit).not.toHaveBeenCalled();
    getManagedAppTxController().transmitOn();
    await vi.waitFor(() => expect(h.submit).toHaveBeenCalledExactlyOnceWith('transmit_on'));
    expect(h.sendPtt).not.toHaveBeenCalled();
    expect(getManagedAppTxController().snapshot()).toMatchObject({ phase: 'idle', fresh: true });

    resolveRefresh();
    await flush();
    expect(h.submit).toHaveBeenCalledTimes(1);
    host.dispose();
  });

  it('coalesces repeated background refresh requests and performs one trailing read', async () => {
    let resolveRefresh!: () => void;
    h.refresh.mockImplementationOnce(() => new Promise<void>((resolve) => { resolveRefresh = resolve; }));
    const host = provideManagedAppTxHost(bindings());
    host.refreshAuthority(3);
    h.session!({ state: 'connected', epoch: 4 });
    host.refreshAuthority(3);
    host.refreshAuthority(3);
    expect(h.refresh).toHaveBeenCalledTimes(1);

    resolveRefresh();
    await flush();
    expect(h.refresh).toHaveBeenCalledTimes(2);
    host.dispose();
  });

  it('does not launch a queued refresh after disposal', async () => {
    let resolveRefresh!: () => void;
    h.refresh.mockImplementationOnce(() => new Promise<void>((resolve) => { resolveRefresh = resolve; }));
    const host = provideManagedAppTxHost(bindings());
    host.refreshAuthority(3);
    h.session!({ state: 'connected', epoch: 4 });
    host.refreshAuthority(3);
    expect(h.refresh).toHaveBeenCalledTimes(1);

    host.dispose();
    resolveRefresh();
    await flush();
    expect(h.refresh).toHaveBeenCalledTimes(1);
  });

  it('invalidates disconnect synchronously and fences its late cleanup after reconnect', async () => {
    const host = provideManagedAppTxHost(bindings());
    host.refreshAuthority(3);
    h.session!({ state: 'connected', epoch: 4 });
    await flush();
    expect(h.invalidate).toHaveBeenCalledTimes(2);

    h.session!({ state: 'disconnected', epoch: 5 });
    expect(h.invalidate).toHaveBeenCalledTimes(3);
    h.session!({ state: 'connected', epoch: 6 });
    expect(h.invalidate).toHaveBeenCalledTimes(4);
    await flush();
    expect(h.invalidate).toHaveBeenCalledTimes(4);
    expect(h.refresh).toHaveBeenCalledTimes(2);
    host.dispose();
  });

  it('routes fractional and disabled TOT edits through the stable facade', async () => {
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();

    await facade.setTot(240);
    await facade.setTot(1.5);
    await facade.setTot(null);
    await expect(facade.setTot(0)).rejects.toThrow(/positive finite/);
    await expect(facade.setTot(Number.NaN)).rejects.toThrow(/positive finite/);
    await expect(facade.setTot(Number.POSITIVE_INFINITY)).rejects.toThrow(/positive finite/);

    expect(h.setTot.mock.calls).toEqual([[240], [1.5], [null]]);
    expect(h.invalidate).not.toHaveBeenCalled();
    host.dispose();
    await flush();
  });

  it('publishes stale projection after a failed TOT write', async () => {
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();
    let published: ManagedTxState | undefined;
    facade.subscribe((state) => { published = state; });
    h.setTot.mockImplementationOnce(async () => {
      h.state = { ...h.state, fresh: false, configuredSeconds: null };
      h.invalidate();
      throw new Error('write failed');
    });

    await expect(facade.setTot(240)).rejects.toThrow('write failed');

    expect(h.invalidate).toHaveBeenCalledTimes(1);
    expect(published).toMatchObject({ fresh: false, configuredSeconds: null });
    host.dispose();
    await flush();
  });

  it('does not retire a newer projection after the TOT dependency reports its handled failure', async () => {
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();
    h.setTot.mockImplementationOnce(async () => {
      h.invalidate();
      h.state = { ...h.state, fresh: false, configuredSeconds: null };
      queueMicrotask(() => {
        h.state = { ...idle(), configuredSeconds: 300 };
      });
      throw new Error('old context write failed');
    });

    await expect(facade.setTot(240)).rejects.toThrow('old context write failed');

    expect(h.invalidate).toHaveBeenCalledTimes(1);
    expect(facade.snapshot()).toMatchObject({ fresh: true, configuredSeconds: 300 });
    host.dispose();
    await flush();
  });

  it('republishes browser-projected countdown ticks and clears that subscription on disposal', async () => {
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();
    const seen: ManagedTxState[] = [];
    facade.subscribe((state) => seen.push(state));

    h.state = { ...idle(), remainingMs: 900 };
    h.presentationTick!();
    h.state = { ...h.state, fresh: false, remainingMs: null };
    h.presentationTick!();

    expect(seen.map(({ fresh, remainingMs }) => [fresh, remainingMs]))
      .toEqual([[true, 900], [false, null]]);
    host.dispose();
    await flush();
    expect(h.offPresentationTick).toHaveBeenCalledTimes(1);
  });

  it('facade pttOff forwards the release cause: automatic preserves, explicit acknowledges (MOR-3753)', async () => {
    const host = provideManagedAppTxHost(bindings());
    const facade = getManagedAppTxController();
    facade.pttOn();
    await flush();
    expect(h.sendPtt).toHaveBeenCalledExactlyOnceWith('ptt_on');
    setTxError(true);

    facade.pttOff({ automatic: true });
    await flush();
    expect(h.stopAudio).toHaveBeenCalledExactlyOnceWith({ automatic: true });
    expect(h.sendPtt.mock.calls.map(([operation]) => operation)).toEqual(['ptt_on', 'ptt_off']);
    expect(getAudioState().txError).toBe(true);

    facade.pttOff();
    await flush();
    expect(h.stopAudio).toHaveBeenCalledTimes(1);
    expect(getAudioState().txError).toBe(false);
    host.dispose();
    await flush();
  });

  it('re-reads a failed first read after 1 s and stops once the document is fresh (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      h.state = { ...idle(), fresh: false };
      h.refresh.mockImplementationOnce(async () => { throw new Error('link timeout'); });
      h.refresh.mockImplementation(async () => { h.state = idle(); });
      const host = provideManagedAppTxHost(bindings());
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);

      await vi.advanceTimersByTimeAsync(999);
      expect(h.refresh).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      await flush();
      expect(getManagedAppTxController().snapshot().fresh).toBe(true);

      await vi.advanceTimersByTimeAsync(10_000);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      host.dispose();
      await flush();
    } finally {
      vi.useRealTimers();
    }
  });

  it('re-reads a stale publish with no host read after 1 s (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      h.refresh.mockImplementation(async () => { h.state = idle(); });
      const host = provideManagedAppTxHost(bindings());
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);

      // The document goes stale with no host read in flight.
      h.state = { ...idle(), fresh: false };
      h.presentationTick!();
      await flush();
      await vi.advanceTimersByTimeAsync(999);
      expect(h.refresh).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      await flush();
      expect(getManagedAppTxController().snapshot().fresh).toBe(true);

      await vi.advanceTimersByTimeAsync(10_000);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      host.dispose();
      await flush();
    } finally {
      vi.useRealTimers();
    }
  });

  it('cancels the armed re-read on a fresh publish (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      const host = provideManagedAppTxHost(bindings());
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);

      h.state = { ...idle(), fresh: false };
      h.presentationTick!();
      await flush();
      expect(vi.getTimerCount()).toBe(1);
      await vi.advanceTimersByTimeAsync(500);
      h.state = idle();
      h.presentationTick!();
      await flush();
      expect(vi.getTimerCount()).toBe(0);
      await vi.advanceTimersByTimeAsync(10_000);
      expect(h.refresh).toHaveBeenCalledTimes(1);
      host.dispose();
      await flush();
    } finally {
      vi.useRealTimers();
    }
  });

  it('backs failing reads off 1 s, 2 s, 5 s, 5 s with a single timer (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      h.state = { ...idle(), fresh: false };
      h.refresh.mockRejectedValue(new Error('link timeout'));
      const host = provideManagedAppTxHost(bindings());
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);
      expect(vi.getTimerCount()).toBe(1);

      await vi.advanceTimersByTimeAsync(999);
      expect(h.refresh).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(1999);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(1);
      expect(h.refresh).toHaveBeenCalledTimes(3);
      await vi.advanceTimersByTimeAsync(4999);
      expect(h.refresh).toHaveBeenCalledTimes(3);
      await vi.advanceTimersByTimeAsync(1);
      expect(h.refresh).toHaveBeenCalledTimes(4);
      await vi.advanceTimersByTimeAsync(4999);
      expect(h.refresh).toHaveBeenCalledTimes(4);
      await vi.advanceTimersByTimeAsync(1);
      expect(h.refresh).toHaveBeenCalledTimes(5);
      host.dispose();
      await flush();
    } finally {
      vi.useRealTimers();
    }
  });

  it('a lost session cancels the pending re-read (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      h.state = { ...idle(), fresh: false };
      h.refresh.mockRejectedValue(new Error('link timeout'));
      const host = provideManagedAppTxHost(bindings());
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);

      // Polling is active in this setup: the first failure is read again.
      await vi.advanceTimersByTimeAsync(1000);
      expect(h.refresh).toHaveBeenCalledTimes(2);

      h.session!({ state: 'disconnected', epoch: 5 });
      await vi.advanceTimersByTimeAsync(10_000);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      host.dispose();
      await flush();
    } finally {
      vi.useRealTimers();
    }
  });

  it('a new context revision cancels the pending re-read and restarts at 1 s (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      h.state = { ...idle(), fresh: false };
      h.refresh.mockRejectedValue(new Error('link timeout'));
      const host = provideManagedAppTxHost(bindings());
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);

      await vi.advanceTimersByTimeAsync(500);
      host.refreshAuthority(5);
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(2);

      // The old 1 s timer never fires; the new revision reads again after 1 s.
      await vi.advanceTimersByTimeAsync(500);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(500);
      expect(h.refresh).toHaveBeenCalledTimes(3);
      host.dispose();
      await flush();
    } finally {
      vi.useRealTimers();
    }
  });

  it('dispose cancels the pending re-read (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      h.state = { ...idle(), fresh: false };
      h.refresh.mockRejectedValue(new Error('link timeout'));
      const host = provideManagedAppTxHost(bindings());
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);

      // Polling is active in this setup: the first failure is read again.
      await vi.advanceTimersByTimeAsync(1000);
      expect(h.refresh).toHaveBeenCalledTimes(2);

      host.dispose();
      await vi.advanceTimersByTimeAsync(10_000);
      expect(h.refresh).toHaveBeenCalledTimes(2);
      await flush();
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not poll a station that answered it has no transmit authority (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      h.state = { ...idle(), fresh: false };
      h.refresh.mockRejectedValue(new Error('link timeout'));
      const host = provideManagedAppTxHost(bindings());
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);

      // The first failure is polled again: polling is active in this setup.
      await vi.advanceTimersByTimeAsync(1000);
      expect(h.refresh).toHaveBeenCalledTimes(2);

      // The station now answers that it has no transmit authority: the
      // already scheduled read still runs once, then polling stops.
      receiveManagedTransmitSnapshot({
        schemaVersion: 1,
        sampledAt: '2026-12-24T00:00:00.000Z',
        managedTransmit: { status: 'unavailable', reason: 'authority_not_composed' },
        txObservation: { observedPtt: 'unknown' },
      });
      await vi.advanceTimersByTimeAsync(2000);
      expect(h.refresh).toHaveBeenCalledTimes(3);
      await vi.advanceTimersByTimeAsync(10_000);
      expect(h.refresh).toHaveBeenCalledTimes(3);
      host.dispose();
      await flush();
      // Leave no trace: the store module is shared with every later test.
      receiveManagedTransmitSnapshot({
        schemaVersion: 1,
        sampledAt: '2026-12-25T00:00:00.000Z',
        managedTransmit: {
          status: 'available', intent: { kind: 'rx' }, releaseRequired: false,
          lastError: null, lastActuation: null, abortErrors: [],
          tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
        },
        txObservation: { observedPtt: 'off' },
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it('a retained unavailable of the previous radio does not stop the next radio\'s first retries (MOR-7129)', async () => {
    vi.useFakeTimers();
    try {
      h.state = { ...idle(), fresh: false };
      h.refresh.mockRejectedValue(new Error('link timeout'));
      const host = provideManagedAppTxHost(bindings());
      // The previous radio answered it has no transmit authority. The
      // stamp is later than every document before it in this file (the
      // previous test leaves 2026-12-25), so the store really holds it.
      receiveManagedTransmitSnapshot({
        schemaVersion: 1,
        sampledAt: '2026-12-26T00:00:00.000Z',
        managedTransmit: { status: 'unavailable', reason: 'authority_not_composed' },
        txObservation: { observedPtt: 'unknown' },
      });
      expect(managedTransmitSnapshot()?.managedTransmit.status).toBe('unavailable');
      host.refreshAuthority(3);
      h.session!({ state: 'connected', epoch: 4 });
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(1);

      // The next radio arrives; its first read fails too. The retained
      // document belongs to the previous radio, so the read is repeated.
      host.refreshAuthority(5);
      await flush();
      expect(h.refresh).toHaveBeenCalledTimes(2);

      await vi.advanceTimersByTimeAsync(1000);
      expect(h.refresh).toHaveBeenCalledTimes(3);
      host.dispose();
      await flush();
      // Leave no trace: the store module is shared with every later test.
      receiveManagedTransmitSnapshot({
        schemaVersion: 1,
        sampledAt: '2026-12-27T00:00:00.000Z',
        managedTransmit: {
          status: 'available', intent: { kind: 'rx' }, releaseRequired: false,
          lastError: null, lastActuation: null, abortErrors: [],
          tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
        },
        txObservation: { observedPtt: 'off' },
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(['lifecycle', 'pre-disconnect', 'session-close', 'dispose'] as const)(
    '%s releases session PTT automatically and preserves the latched failure (MOR-3753)',
    async (release) => {
      const host = provideManagedAppTxHost(bindings());
      const facade = getManagedAppTxController();
      facade.pttOn();
      await flush();
      expect(h.sendPtt).toHaveBeenCalledExactlyOnceWith('ptt_on');
      setTxError(true);

      if (release === 'lifecycle') h.lifecycle!();
      if (release === 'pre-disconnect') await h.barrier!();
      if (release === 'session-close') h.session!({ state: 'disconnected', epoch: 5 });
      if (release === 'dispose') host.dispose();
      await vi.waitFor(() => expect(h.sendPtt).toHaveBeenCalledWith('ptt_off'));
      await flush();

      expect(h.stopAudio).toHaveBeenCalledExactlyOnceWith({ automatic: true });
      expect(getAudioState().txError).toBe(true);

      // A later explicit user release still acknowledges the latch.
      if (release !== 'dispose') {
        facade.pttOff();
        await flush();
        expect(getAudioState().txError).toBe(false);
      } else {
        setTxError(false);
      }
      host.dispose();
      await flush();
    },
  );
});

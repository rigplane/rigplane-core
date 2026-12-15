import { getContext, setContext } from 'svelte';
import { createManagedBrowserDependencies } from './browser-dependencies';
import { ManagedTxController } from './managed-controller';
import type { ManagedTxState } from './managed-state';

type Listener = (state: Readonly<ManagedTxState>) => void;
export type ManagedAppTxController = Readonly<{
  snapshot(): Readonly<ManagedTxState>;
  subscribe(listener: Listener): () => void;
  pttOn(): void;
  /** User release by default (acknowledges a latched failure);
   *  { automatic: true } is teardown-owned cleanup and preserves it. */
  pttOff(options?: { automatic?: boolean }): void;
  transmitOn(): void;
  forceOff(): void;
  setTot(configuredSeconds: number | null): Promise<void>;
}>;
export type ManagedAppTxHost = Readonly<{
  refreshAuthority(providerGeneration: number | null): void;
  release(): Promise<void>;
  dispose(): void;
}>;
export interface ManagedAppTxHostBindings {
  registerPreDisconnectBarrier(barrier: () => Promise<void>): () => void;
  lifecycleReleaseSource(release: () => void): () => void;
}

const contextKey = Symbol('ManagedAppTxController');
const noop = () => {};

export function getManagedAppTxController(): ManagedAppTxController {
  const controller = getContext<ManagedAppTxController | undefined>(contextKey);
  if (!controller) throw new Error('Managed App TX host is not provided');
  return controller;
}

export function provideManagedAppTxHost(bindings: ManagedAppTxHostBindings): ManagedAppTxHost {
  if (getContext<ManagedAppTxController | undefined>(contextKey)) {
    throw new Error('Managed App TX host is already provided');
  }
  const browser = createManagedBrowserDependencies();
  const controller = new ManagedTxController(browser.dependencies);
  let disposed = false;
  let controlSessionEpoch: number | null = null;
  let providerGeneration: number | null = null;
  // Last CONFIRMED generation. `providerGeneration` goes null when the
  // generation is unknown (a disconnect cleared the radio state); this one
  // survives that, so a reconnect can tell "same radio again" from "new
  // radio" without the unknown interval looking like a change.
  let lastKnownProviderGeneration: number | null = null;
  let contextRevision = 0;
  let refreshInFlight: { revision: number; promise: Promise<void>; queued: boolean } | null = null;
  let sessionBoundaryRevision = 0;
  const startRefresh = () => {
    if (disposed) return;
    if (controlSessionEpoch === null || providerGeneration === null) return;
    if (refreshInFlight?.revision === contextRevision) {
      refreshInFlight.queued = true;
      return;
    }
    const revision = contextRevision;
    const promise = controller.refresh().finally(() => {
      if (refreshInFlight?.promise !== promise) return;
      const rerun = refreshInFlight.queued && contextRevision === revision;
      refreshInFlight = null;
      if (rerun) startRefresh();
    });
    refreshInFlight = { revision, promise, queued: false };
  };
  const refreshAuthority = (nextProviderGeneration: number | null) => {
    if (disposed) return;
    const next = Number.isSafeInteger(nextProviderGeneration) && nextProviderGeneration! >= 0
      ? nextProviderGeneration
      : null;
    if (next === null) {
      // Generation unknown (disconnect cleared the radio state): only
      // freshness is invalidated. The last known generation and the latched
      // history survive, so the fault line stays until a fresh snapshot
      // supersedes it — and a same-generation reconnect finds it intact.
      // The MOR-5457 claim rule below applies here unchanged.
      if (providerGeneration !== null) {
        const wasFresh = controller.snapshot().fresh;
        providerGeneration = null;
        contextRevision++;
        controller.invalidate();
        if (wasFresh) controller.clearClaim();
      }
      startRefresh();
      return;
    }
    const isNewAuthority = lastKnownProviderGeneration !== null
      && lastKnownProviderGeneration !== next;
    lastKnownProviderGeneration = next;
    if (providerGeneration !== next) {
      // MOR-5457: a generation change while the previous state was still
      // fresh is a radio change — the retained claim belongs to the old
      // radio and clears. A generation change arriving through a stale
      // reconnect gap keeps the claim until positive RX evidence.
      const wasFresh = controller.snapshot().fresh;
      providerGeneration = next;
      contextRevision++;
      // A confirmed generation that differs from the previous KNOWN one is
      // a different radio/authority: drop the latched history so it cannot
      // leak across radios. A first known generation, and a return to the
      // known generation after an unknown interval, only invalidate
      // freshness and keep the history through `invalidate()`.
      if (isNewAuthority) controller.resetForNewAuthority();
      else controller.invalidate();
      if (wasFresh) controller.clearClaim();
    }
    startRefresh();
  };
  const release = async () => { if (!disposed) await controller.releaseSession(); };
  const facade = Object.freeze<ManagedAppTxController>({
    snapshot: () => controller.snapshot(),
    subscribe: (listener) => disposed ? noop : controller.subscribe(listener),
    pttOn: () => { if (!disposed) controller.pttOn(); },
    pttOff: (options) => { if (!disposed) void controller.pttOff(options); },
    transmitOn: () => { if (!disposed) controller.transmitOn(); },
    forceOff: () => { if (!disposed) void controller.forceOff(); },
    setTot: (configuredSeconds) => disposed
      ? Promise.resolve()
      : controller.setTot(configuredSeconds),
  });
  let offSession = noop;
  let offBarrier = noop;
  let offLifecycle = noop;
  const dispose = () => {
    if (disposed) return;
    disposed = true;
    for (const cleanup of [offBarrier, offSession, offLifecycle]) cleanup();
    void controller.releaseSession().finally(() => {
      controller.dispose();
      browser.dispose();
    });
  };
  try {
    offSession = browser.subscribeSession((session) => {
      const boundary = ++sessionBoundaryRevision;
      if (session.state === 'connected') {
        if (controlSessionEpoch !== session.epoch) {
          controlSessionEpoch = session.epoch;
          contextRevision++;
          controller.invalidate();
        }
        startRefresh();
      } else {
        controlSessionEpoch = null;
        contextRevision++;
        controller.invalidate();
        void controller.releaseSession().finally(() => {
          if (sessionBoundaryRevision === boundary && controlSessionEpoch === null) {
            controller.abandonSession();
          }
        });
      }
    });
    // The pre-disconnect barrier is the intentional-disconnect signal
    // (MOR-5457): after releasing, the retained claim clears so no lamp
    // stays lit for a radio the user chose to leave. Lifecycle releases
    // (page hide, blur) are not disconnects and keep the claim.
    offBarrier = bindings.registerPreDisconnectBarrier(async () => {
      await release();
      controller.clearClaim();
    });
    offLifecycle = bindings.lifecycleReleaseSource(() => { void release(); });
    setContext(contextKey, facade);
    return Object.freeze({ refreshAuthority, release, dispose });
  } catch (error) {
    dispose();
    throw error;
  }
}

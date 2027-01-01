import { getContext, setContext } from 'svelte';
import { createManagedBrowserDependencies } from './browser-dependencies';
import { ManagedTxController } from './managed-controller';
import { controllerClient } from '$lib/transport/controller-client';
import { managedTransmitAppliedRevision, managedTransmitSnapshot } from '$lib/stores/managed-transmit.svelte';
import type { ManagedTxState } from './managed-state';

type Listener = (state: Readonly<ManagedTxState>) => void;
export type ManagedAppTxController = Readonly<{
  snapshot(): Readonly<ManagedTxState>;
  subscribe(listener: Listener): () => void;
  pttOn(registerUnsentCancel?: (cancel: () => void) => void): boolean;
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
  // A late session re-attaches the control channel: only over a connected one
  // (not after a disconnect), and never over a transmission (MOR-4646).
  const offLateSession = controllerClient.setLateSessionGate(
    () => controlSessionEpoch !== null && !controller.transmissionInPlay(),
  );
  let providerGeneration: number | null = null;
  let contextRevision = 0;
  // Store revision at the last context change: an older answer is retained.
  let contextAppliedRevision = managedTransmitAppliedRevision();
  let refreshInFlight: { revision: number; promise: Promise<void>; queued: boolean } | null = null;
  let sessionBoundaryRevision = 0;
  // MOR-7129: one re-read timer heals a stale document on its own.
  // Pauses run 1 s, 2 s, 5 s; a fresh state or new context restarts at 1 s.
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let retryStep = 0;
  let retryRevision = -1;
  const RETRY_DELAYS_MS = [1000, 2000, 5000];
  const clearRetryTimer = () => {
    if (retryTimer !== null) { clearTimeout(retryTimer); retryTimer = null; }
  };
  // An answered no-authority document ends polling, not with a new read —
  // but only when answered in this context (MOR-7129).
  const authorityAnsweredUnavailable = () =>
    managedTransmitSnapshot()?.managedTransmit.status === 'unavailable'
    && managedTransmitAppliedRevision() > contextAppliedRevision;
  const maybeArmStaleTimer = () => {
    if (disposed) return;
    if (controlSessionEpoch === null || providerGeneration === null) return;
    if (refreshInFlight !== null || retryTimer !== null) return;
    if (controller.snapshot().fresh || authorityAnsweredUnavailable()) {
      retryStep = 0;
      retryRevision = contextRevision;
      return;
    }
    if (retryRevision !== contextRevision) { retryStep = 0; retryRevision = contextRevision; }
    const delay = RETRY_DELAYS_MS[Math.min(retryStep, RETRY_DELAYS_MS.length - 1)];
    retryStep += 1;
    retryTimer = setTimeout(() => {
      retryTimer = null;
      startRefresh();
    }, delay);
  };
  const onControllerState = (state: ManagedTxState) => {
    if (disposed) return;
    if (state.fresh) {
      retryStep = 0;
      retryRevision = contextRevision;
      clearRetryTimer();
      return;
    }
    maybeArmStaleTimer();
  };
  const startRefresh = () => {
    clearRetryTimer();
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
      else maybeArmStaleTimer();
    });
    refreshInFlight = { revision, promise, queued: false };
  };
  const refreshAuthority = (nextProviderGeneration: number | null) => {
    if (disposed) return;
    const next = Number.isSafeInteger(nextProviderGeneration) && nextProviderGeneration! >= 0
      ? nextProviderGeneration
      : null;
    if (providerGeneration !== next) {
      // MOR-5457: a generation change while the previous state was still
      // fresh is a radio change — the retained claim belongs to the old
      // radio and clears. A generation change arriving through a stale
      // reconnect gap keeps the claim until positive RX evidence.
      const wasFresh = controller.snapshot().fresh;
      providerGeneration = next;
      contextRevision++;
      contextAppliedRevision = managedTransmitAppliedRevision();
      // MOR-6111: a start still waiting for the microphone belongs to the
      // old provider — drop it before it can be sent on the new one.
      controller.dropUnsentStart();
      controller.invalidate();
      if (wasFresh) controller.clearClaim();
    }
    startRefresh();
  };
  const release = async () => { if (!disposed) await controller.releaseSession(); };
  const facade = Object.freeze<ManagedAppTxController>({
    snapshot: () => controller.snapshot(),
    subscribe: (listener) => disposed ? noop : controller.subscribe(listener),
    pttOn: (registerUnsentCancel) => disposed ? false : controller.pttOn(registerUnsentCancel),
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
  let offController = noop;
  const dispose = () => {
    if (disposed) return;
    disposed = true;
    clearRetryTimer();
    for (const cleanup of [offBarrier, offSession, offLifecycle, offController]) cleanup();
    void controller.releaseSession().finally(() => {
      offLateSession();
      controller.dispose();
      browser.dispose();
    });
  };
  try {
    offController = controller.subscribe(onControllerState);
    offSession = browser.subscribeSession((session) => {
      const boundary = ++sessionBoundaryRevision;
      if (session.state === 'connected') {
        if (controlSessionEpoch !== session.epoch) {
          controlSessionEpoch = session.epoch;
          contextRevision++;
          contextAppliedRevision = managedTransmitAppliedRevision();
          controller.invalidate();
        }
        startRefresh();
      } else {
        controlSessionEpoch = null;
        contextRevision++;
        contextAppliedRevision = managedTransmitAppliedRevision();
        controller.invalidate();
        clearRetryTimer();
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

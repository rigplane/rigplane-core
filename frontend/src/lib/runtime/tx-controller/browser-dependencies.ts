import { getTxAudioControl } from '$lib/runtime/adapters/tx-adapter';
import {
  invalidateManagedTransmit, managedTransmitAppliedRevision, managedTransmitIsStale,
  managedTransmitRemainingMs, managedTransmitSnapshot, refreshManagedTransmit,
  setManagedTransmitTot, submitManagedTransmit,
} from '$lib/stores/managed-transmit.svelte';
import { ManagedTransmitError } from '$lib/transport/managed-transmit-client';
import { managedTxRefusalToastCode } from '$lib/types/managed-transmit';
import { messageFromReasonCode } from '$lib/i18n';
import { makeCommandId } from '$lib/types/protocol';
import {
  emitLocalNotification, getControlSession, onCommandDelivery, onControlSessionTransition, onMessage, sendCommand,
  type CommandDeliveryEvent, type ControlSessionTransition,
} from '$lib/transport/ws-client';
import { LocalTxRefusal, type ManagedTxDependencies, type PttOperation } from './managed-controller';
import { projectManagedTx } from './managed-state';

type Unsubscribe = () => void;
const noop = () => {};
const PRESENTATION_TICK_MS = 250;
const terminalOutcome = (event: CommandDeliveryEvent): 'accepted' | 'rejected' | null => {
  if (event.kind === 'response-ok') return 'accepted';
  if (event.kind === 'response-error' || event.kind === 'error') return 'rejected';
  return null;
};

/** One browser transport owner: terminal WS PTT delivery plus canonical HTTP projection. */
export function createManagedBrowserDependencies() {
  const audio = getTxAudioControl();
  const cleanups = new Set<Unsubscribe>();
  const pending = new Set<(outcome: 'accepted' | 'rejected') => void>();
  const presentationListeners = new Set<() => void>();
  let presentationTimer: ReturnType<typeof setInterval> | null = null;
  let disposed = false;
  let latchRefusal: ManagedTransmitError | undefined;
  // MOR-6111: a PTT hold refused before it reached the server was already
  // told by this module (the degraded-link warning inside sendCommand, or
  // the controllerLost notice below) — the controller's latch-refusal call
  // for the same hold must not add a second, generic one. Cleared on every
  // new send so a superseded hold never mutes a later refusal.
  let pttLocalRefusalTold = false;
  const stopPresentationTicker = () => {
    if (presentationTimer === null) return;
    clearInterval(presentationTimer);
    presentationTimer = null;
  };
  const startPresentationTicker = () => {
    if (disposed || presentationTimer !== null || presentationListeners.size === 0) return;
    presentationTimer = setInterval(() => {
      if (disposed) return;
      for (const listener of presentationListeners) listener();
    }, PRESENTATION_TICK_MS);
  };
  const onPresentationTick = (listener: () => void): Unsubscribe => {
    if (disposed) return noop;
    presentationListeners.add(listener);
    startPresentationTicker();
    return () => {
      presentationListeners.delete(listener);
      if (presentationListeners.size === 0) stopPresentationTicker();
    };
  };
  const track = (unsubscribe: Unsubscribe): Unsubscribe => {
    if (disposed) { unsubscribe(); return noop; }
    let active = true;
    const remove = () => {
      if (!active) return;
      active = false;
      cleanups.delete(remove);
      unsubscribe();
    };
    cleanups.add(remove);
    return remove;
  };
  // MOR-6111: the press-time generation rides only on a positive request;
  // releases never carry it, and an unknown generation sends no field.
  const pressGenerationParam = (value: number | null | undefined) => (
    Number.isSafeInteger(value) && (value as number) >= 0 ? { providerGeneration: value as number } : {}
  );
  const sendPtt = (operation: PttOperation, providerGeneration?: number | null): Promise<'accepted' | 'rejected'> => {
    // A superseded hold leaves a stale flag behind (its latch-refusal call
    // never runs); a new send owns the flag from here.
    pttLocalRefusalTold = false;
    if (disposed) return Promise.resolve('rejected');
    const commandId = makeCommandId();
    const params = operation === 'ptt_on' ? pressGenerationParam(providerGeneration) : {};
    return new Promise((resolve) => {
      let settled = false;
      const finish = (outcome: 'accepted' | 'rejected') => {
        if (settled) return;
        settled = true;
        pending.delete(finish);
        resolve(outcome);
      };
      pending.add(finish);
      let remove = noop;
      remove = track(onCommandDelivery((event) => {
        if (event.commandId !== commandId) return;
        const outcome = terminalOutcome(event);
        if (outcome === null) return;
        remove();
        finish(outcome);
        void refreshManagedTransmit().catch(() => invalidateManagedTransmit());
      }));
      if (!sendCommand(operation, params, commandId)) {
        remove();
        finish('rejected');
        if (operation === 'ptt_on') {
          pttLocalRefusalTold = true;
          // MOR-4651: sendCommand also refuses on a LIVE session while the
          // radio link is degraded (its own warning already ran there);
          // claim a lost control connection only when that is what happened.
          if (getControlSession().state !== 'connected') {
            console.warn('[tx] PTT start refused: control_link_unavailable');
            emitLocalNotification('error', 'The control connection is unavailable. Reconnect to transmit.', 'controllerLost');
          }
        }
      }
    });
  };
  // MOR-5457: the retained claim is armed by the reconnect gap alone — a
  // STALE document whose last server truth was keyed or owed. A fresh
  // keyed document does not arm it (a key is not a reconnect): armed
  // there, the claim outlived an ordinary release on a radio whose
  // readback never says `off`, as a permanent false "release owed". It
  // dies on positive RX evidence or on an explicit clear (intentional
  // disconnect / radio change), and `projectManagedTx` consults it only
  // on a radio whose readback can still observe that RX. It is
  // claim-only (see `projectManagedTx`): it never carries intent into
  // gesture routing or PTT admission.
  let retainedClaim = false;
  let claimSuppressed = false;
  const dependencies: ManagedTxDependencies = {
    snapshot: () => {
      const document = managedTransmitSnapshot();
      const stale = managedTransmitIsStale();
      if (claimSuppressed) {
        // Suppression lasts until a fresh document arrives; that
        // document's own facts (not the cleared claim) then govern.
        if (stale || document?.managedTransmit.status !== 'available') {
          return projectManagedTx(null, false);
        }
        claimSuppressed = false;
      }
      if (document?.managedTransmit.status === 'available') {
        const managed = document.managedTransmit;
        const observedPtt = document.txObservation.observedPtt;
        const owed = managed.releaseRequired || managed.intent.kind !== 'rx' || observedPtt === 'on';
        const positiveRx = managed.intent.kind === 'rx' && observedPtt === 'off' && !managed.releaseRequired;
        if (stale) {
          if (owed) retainedClaim = true;
        } else if (positiveRx) {
          retainedClaim = false;
        }
      }
      return projectManagedTx(
        document, stale, managedTransmitRemainingMs(), retainedClaim,
      );
    },
    clearClaim: () => { retainedClaim = false; claimSuppressed = true; },
    refresh: () => refreshManagedTransmit(),
    invalidate: invalidateManagedTransmit,
    snapshotRevision: managedTransmitAppliedRevision,
    sendPtt,
    submit: async (operation, providerGeneration) => {
      if (operation === 'transmit_on') latchRefusal = undefined;
      try {
        // MOR-6111: an unknown generation sends no field (the call keeps
        // the legacy shape); a known one rides with the request.
        const field = operation === 'transmit_on' ? pressGenerationParam(providerGeneration) : {};
        return await ('providerGeneration' in field
          ? submitManagedTransmit(operation, field.providerGeneration)
          : submitManagedTransmit(operation));
      }
      catch (error) {
        if (!(error instanceof ManagedTransmitError) || error.status !== 409) throw error;
        if (operation === 'transmit_on') latchRefusal = error;
        await refreshManagedTransmit().catch(() => invalidateManagedTransmit());
        return 'rejected';
      }
    },
    onLatchRefusal: (error) => {
      // MOR-6111: a locally refused PTT hold was already told above; the
      // controller reports every refusal, but only the first notice ships.
      const locallyTold = pttLocalRefusalTold;
      pttLocalRefusalTold = false;
      if (error === undefined && locallyTold) return;
      error ??= latchRefusal;
      latchRefusal = undefined;
      const code = error instanceof ManagedTransmitError || error instanceof LocalTxRefusal ? error.code
        : error === undefined ? 'tx_request_rejected' : 'tx_request_failed';
      console.warn(`[tx] Latch start refused: ${code}`);
      const toastCode = managedTxRefusalToastCode(code);
      emitLocalNotification('error', messageFromReasonCode(toastCode), toastCode);
    },
    setTot: setManagedTransmitTot,
    onPresentationTick,
    onAuthorityChanged: (handler) => disposed
      ? noop
      : track(onMessage((message) => {
        if (disposed) return;
        if (message.type !== 'event') return;
        if ((message as { name?: unknown }).name !== 'managed_transmit_changed') return;
        if (getControlSession().state !== 'connected') return;
        handler();
      })),
    startAudio: () => disposed
      ? Promise.resolve('TX browser dependencies disposed')
      : audio.startManagedTx(),
    stopLocalAudio: audio.stopLocalAudio,
    onAudioDied: (handler) => disposed ? noop : track(audio.onTxAudioDied(handler)),
  };
  return {
    dependencies,
    subscribeSession: (handler: (session: ControlSessionTransition) => void) => disposed
      ? noop
      : track(onControlSessionTransition((session) => { if (!disposed) handler(session); })),
    dispose: () => {
      if (disposed) return;
      disposed = true;
      stopPresentationTicker();
      presentationListeners.clear();
      for (const finish of pending) finish('rejected');
      pending.clear();
      for (const remove of [...cleanups]) remove();
      cleanups.clear();
    },
  };
}

import { getTxAudioControl } from '$lib/runtime/adapters/tx-adapter';
import {
  invalidateManagedTransmit, managedTransmitAppliedRevision, managedTransmitIsStale,
  managedTransmitRemainingMs, managedTransmitSnapshot, receiveManagedTransmitSnapshot, refreshManagedTransmit,
  setManagedTransmitTot, submitManagedTransmit,
} from '$lib/stores/managed-transmit.svelte';
import { isLiveRadioAvailable as isLiveRadioAvailableStore } from '$lib/stores/connection.svelte';
import { ManagedTransmitError } from '$lib/transport/managed-transmit-client';
import { ControllerClientError } from '$lib/transport/controller-client';
import type { ManagedTransmitDocument } from '$lib/types/managed-transmit';
import { managedTxRefusalToastCode, validateManagedTransmitDocument } from '$lib/types/managed-transmit';
import { messageFromReasonCode } from '$lib/i18n';
import { makeCommandId } from '$lib/types/protocol';
import {
  emitLocalNotification, getControlSession, onCommandDelivery, onControlSessionTransition, onMessage,
  reportRadioLinkRefusal, sendCommand,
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

/** A document whose server truth is keyed or owed — the page's read and an event share this gate. */
const saysTransmit = (
  managed: Extract<ManagedTransmitDocument['managedTransmit'], { status: 'available' }>,
  observedPtt: ManagedTransmitDocument['txObservation']['observedPtt'],
): boolean => managed.releaseRequired || managed.intent.kind !== 'rx' || observedPtt === 'on';

/** One browser transport owner: terminal WS PTT delivery plus canonical HTTP projection. */
export function createManagedBrowserDependencies() {
  const audio = getTxAudioControl();
  const cleanups = new Set<Unsubscribe>();
  const pending = new Set<(outcome: 'accepted' | 'rejected') => void>();
  const presentationListeners = new Set<() => void>();
  let presentationTimer: ReturnType<typeof setInterval> | null = null;
  let disposed = false;
  let latchRefusal: ManagedTransmitError | undefined;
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
  const sendPtt = (operation: PttOperation): Promise<'accepted' | 'rejected'> => {
    if (disposed) return Promise.resolve('rejected');
    const commandId = makeCommandId();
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
      if (!sendCommand(operation, {}, commandId)) {
        remove();
        finish('rejected');
        if (operation === 'ptt_on') {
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
  // MOR-5766: own key with no readable answer yet — uncertain while stale.
  // No document ends it while the answer is missing; after the answer only
  // a receive applied later ends it. A refusal, or an explicit clear, ends
  // it at once.
  let keyUnconfirmed = false;
  let keyAnswered = false;
  let keyAnsweredAt = 0;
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
        const owed = saysTransmit(managed, observedPtt);
        // A radio without TX readback never observes 'off': there a fresh
        // receive with no release owed ends the key claim too, as the
        // projection itself reads such a document (see projectManagedTx).
        const settlingRx = managed.intent.kind === 'rx' && !managed.releaseRequired
          && (observedPtt === 'off' || (managed.txReadback ?? 'supported') === 'unsupported');
        if (stale) {
          if (owed) retainedClaim = true;
        } else if (settlingRx) {
          retainedClaim = false;
          if (keyAnswered && managedTransmitAppliedRevision() > keyAnsweredAt) keyUnconfirmed = false;
        }
      }
      return projectManagedTx(
        document, stale, managedTransmitRemainingMs(), retainedClaim, keyUnconfirmed,
      );
    },
    clearClaim: () => {
      retainedClaim = false;
      keyUnconfirmed = false;
      keyAnswered = false;
      claimSuppressed = true;
    },
    noteKeySent: () => {
      keyUnconfirmed = true;
      keyAnswered = false;
    },
    noteKeyAnswered: () => {
      keyUnconfirmed = true;
      keyAnswered = true;
      keyAnsweredAt = managedTransmitAppliedRevision();
    },
    clearKeyClaim: () => { keyUnconfirmed = false; keyAnswered = false; },
    // A refusal is the station's own denial below 500, or a local refusal
    // with nothing sent — never an unreadable failure (502/504 may have keyed).
    isRefusal: (error: unknown): boolean =>
      error instanceof LocalTxRefusal
      || error instanceof ControllerClientError
      || (error instanceof ManagedTransmitError && error.status < 500),
    // MOR-6111: the same liveness `sendCommand` gates a hold on, inert while
    // the control session is down (then the transport's own policy owns it).
    isLiveRadioAvailable: () => getControlSession().state !== 'connected' || isLiveRadioAvailableStore(true),
    refresh: () => refreshManagedTransmit(),
    invalidate: invalidateManagedTransmit,
    snapshotRevision: managedTransmitAppliedRevision,
    sendPtt,
    submit: async (operation) => {
      if (operation === 'transmit_on') latchRefusal = undefined;
      try { return await submitManagedTransmit(operation); }
      catch (error) {
        if (!(error instanceof ManagedTransmitError) || error.status !== 409) throw error;
        if (operation === 'transmit_on') latchRefusal = error;
        await refreshManagedTransmit().catch(() => invalidateManagedTransmit());
        return 'rejected';
      }
    },
    onLatchRefusal: (error) => {
      error ??= latchRefusal;
      latchRefusal = undefined;
      const code = error instanceof ManagedTransmitError || error instanceof LocalTxRefusal ? error.code
        : error === undefined ? 'tx_request_rejected' : 'tx_request_failed';
      console.warn(`[tx] Latch start refused: ${code}`);
      const toastCode = managedTxRefusalToastCode(code);
      emitLocalNotification('error', messageFromReasonCode(toastCode), toastCode);
    },
    onStopFailed: (error) => {
      const code = error instanceof ManagedTransmitError || error instanceof LocalTxRefusal ? error.code
        : error === undefined ? 'tx_request_rejected' : 'tx_request_failed';
      console.warn(`[tx] Stop request failed: ${code}`);
      emitLocalNotification('error', messageFromReasonCode('txStopFailed'), 'txStopFailed');
    },
    onRadioLinkRefusal: (operation) => reportRadioLinkRefusal(operation),
    setTot: setManagedTransmitTot,
    onPresentationTick,
    onAuthorityChanged: (handler) => disposed
      ? noop
      : track(onMessage((message) => {
        if (disposed) return;
        if (message.type !== 'event') return;
        if ((message as { name?: unknown }).name !== 'managed_transmit_changed') return;
        if (getControlSession().state !== 'connected') return;
        // A queued event can predate this page's own key or stop, and a
        // receive one only repeats what the refetch brings: apply a keyed
        // document over a fresh picture, then refetch as before.
        const data = (message as { data?: unknown }).data;
        let eventDocument: ManagedTransmitDocument | undefined;
        if (data === undefined) {
          console.warn('[tx] Managed transmit event carried no document; refetching');
        } else {
          try {
            eventDocument = validateManagedTransmitDocument(data);
          } catch {
            console.warn('[tx] Managed transmit event carried an unusable document; refetching');
          }
        }
        if (eventDocument !== undefined
          && eventDocument.managedTransmit.status === 'available'
          && saysTransmit(eventDocument.managedTransmit, eventDocument.txObservation.observedPtt)
          && !managedTransmitIsStale()) {
          receiveManagedTransmitSnapshot(eventDocument);
        }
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

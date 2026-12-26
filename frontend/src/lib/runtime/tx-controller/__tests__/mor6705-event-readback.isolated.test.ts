import { describe, expect, it } from 'vitest';
import {
  ManagedTxController,
  type ManagedOperation,
  type ManagedTxDependencies,
  type PttOperation,
} from '../managed-controller';
import type { ManagedTxState } from '../managed-state';

// MOR-6705: a `managed_transmit_changed` event document is not this page's
// readback — it can predate the key or stop, and it triggers a new refresh
// that supersedes the in-flight GET. Only a document applied from the
// page's own request may settle unconfirmed-stop debts or end an ON cycle.
// The fake below therefore tracks two revisions, like the real store: every
// applied document advances `appliedRevision`, but only the page's own GETs
// advance `ownReadRevision`. An event lands through `applyEvent` (applied
// revision only) while the refresh under test is held on a gate and answers
// with nothing new (superseded GET) — so the own-read revision cannot
// advance during it.

type Outcome = 'accepted' | 'rejected';

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flush(turns = 12) {
  for (let i = 0; i < turns; i += 1) await Promise.resolve();
}

const idleRx = (): ManagedTxState => ({
  phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none',
  fault: null, faultDetail: null,
  fresh: true, releaseRequired: false, configuredSeconds: 180,
  remainingMs: null, lastOperation: null,
});

const keyedHold = (): ManagedTxState => ({
  phase: 'active', intent: 'momentary', radioTx: 'on', txRisk: 'confirmed-on',
  fault: null, faultDetail: null,
  fresh: true, releaseRequired: true, configuredSeconds: 180,
  remainingMs: null, lastOperation: 'ptt_on',
});

const keyedLatch = (): ManagedTxState => ({
  phase: 'active', intent: 'latched', radioTx: 'on', txRisk: 'confirmed-on',
  fault: null, faultDetail: null,
  fresh: true, releaseRequired: true, configuredSeconds: 180,
  remainingMs: null, lastOperation: 'transmit_on',
});

// A releasing document: intent rx with the release still owed.
const releasingRx = (): ManagedTxState => ({
  phase: 'releasing', intent: null, radioTx: 'off', txRisk: 'uncertain',
  fault: null, faultDetail: null,
  fresh: true, releaseRequired: true, configuredSeconds: 180,
  remainingMs: null, lastOperation: null,
});

function createRevisionFake() {
  let state: ManagedTxState = idleRx();
  let serverState: ManagedTxState = idleRx();
  let appliedRevision = 0;
  let ownReadRevision = 0;
  let heldRefresh: Promise<unknown> | null = null;
  const pttCalls: PttOperation[] = [];
  const submitCalls: ManagedOperation[] = [];
  let heldSubmit: { operation: ManagedOperation; promise: Promise<Outcome> } | null = null;

  const dependencies: ManagedTxDependencies = {
    snapshot: () => state,
    refresh: async () => {
      // A held refresh is the superseded GET: it answers with nothing new.
      if (heldRefresh !== null) {
        await heldRefresh;
        return;
      }
      state = { ...serverState };
      appliedRevision += 1;
      ownReadRevision += 1;
    },
    invalidate: () => { state = { ...state, fresh: false }; },
    snapshotRevision: () => appliedRevision,
    ownReadRevision: () => ownReadRevision,
    sendPtt: async (operation) => {
      pttCalls.push(operation);
      return 'accepted';
    },
    submit: async (operation) => {
      submitCalls.push(operation);
      if (heldSubmit !== null && heldSubmit.operation === operation) {
        const pending = heldSubmit.promise;
        heldSubmit = null;
        return pending;
      }
      return 'accepted';
    },
    setTot: async () => {},
    startAudio: async () => null,
    stopLocalAudio: () => {},
    onAudioDied: () => () => {},
  };

  const controller = new ManagedTxController(dependencies);
  return {
    controller,
    pttCalls,
    submitCalls,
    serve: (next: ManagedTxState) => { serverState = { ...next }; },
    holdRefresh: (gate: Promise<unknown>) => { heldRefresh = gate; },
    releaseRefresh: () => { heldRefresh = null; },
    holdSubmit: (operation: ManagedOperation, promise: Promise<Outcome>) => {
      heldSubmit = { operation, promise };
    },
    // A queued event document: same store, same applied revision — but not
    // this page's readback, so the own-read revision does not advance.
    applyEvent: (next: ManagedTxState) => {
      state = { ...next, fresh: true };
      appliedRevision += 1;
    },
  };
}

describe('ManagedTxController event readback (MOR-6705)', () => {
  it('(a) a releasing event during the accept refresh never ends the hold: release still sends ptt_off', async () => {
    const rig = createRevisionFake();
    rig.serve(keyedHold());
    // The accept's own refresh is superseded by the event's refetch, so it
    // answers with nothing new.
    const gate = deferred<void>();
    rig.holdRefresh(gate.promise);

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    // The queued releasing document lands mid-refresh through the event
    // path, then the superseded GET answers with nothing new.
    rig.applyEvent(releasingRx());
    gate.resolve();
    await flush();
    rig.releaseRefresh();

    await rig.controller.pttOff();

    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
  });

  it('(b) a queued ptt event during a refresh never clears the unconfirmed latch stop: the next press stops again', async () => {
    const rig = createRevisionFake();
    rig.serve(keyedLatch());
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    const stop = deferred<Outcome>();
    rig.holdSubmit('force_off', stop.promise);
    rig.controller.pttOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    // The stop is still unanswered. A queued ptt document lands
    // mid-refresh through the event path; the GET it triggered was
    // superseded and answers with nothing new.
    const gate = deferred<void>();
    rig.holdRefresh(gate.promise);
    const refreshing = rig.controller.refresh();
    await flush();
    rig.applyEvent(keyedHold());
    gate.resolve();
    await refreshing;
    await flush();
    rig.releaseRefresh();

    // The debt survived, so the next press stops again instead of keying.
    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);

    stop.resolve('accepted');
    await flush();
  });

  it('(b) a queued releasing event during a refresh never clears the unconfirmed hold stop: release still sends ptt_off', async () => {
    const rig = createRevisionFake();
    rig.serve(keyedHold());
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    // The hold's stop goes out and stays unanswered: the hold debt is armed.
    const stop = deferred<Outcome>();
    rig.holdSubmit('force_off', stop.promise);
    void rig.controller.forceOff({ automatic: true });
    await flush();

    // A queued releasing document lands mid-refresh through the event
    // path; the GET it triggered was superseded and answers with nothing new.
    const gate = deferred<void>();
    rig.holdRefresh(gate.promise);
    const refreshing = rig.controller.refresh();
    await flush();
    rig.applyEvent(releasingRx());
    gate.resolve();
    await refreshing;
    await flush();
    rig.releaseRefresh();

    // The debt survived, so the release still sends its ptt_off.
    await rig.controller.pttOff();

    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);

    stop.resolve('accepted');
    await flush();
  });

  it('(b) a queued ptt event during a refresh never demotes a re-keyed latch: the hold press stops the new latch', async () => {
    const rig = createRevisionFake();
    rig.serve(keyedLatch());
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    // An automatic stop of the latch goes out and stays unanswered.
    const stop = deferred<Outcome>();
    rig.holdSubmit('force_off', stop.promise);
    void rig.controller.forceOff({ automatic: true });
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    // The page re-keys while the stop is unanswered and the new key is
    // accepted; its ON cycle is still open.
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on']);

    // A queued ptt document lands mid-refresh through the event path; the
    // GET it triggered was superseded and answers with nothing new.
    const gate = deferred<void>();
    rig.holdRefresh(gate.promise);
    const refreshing = rig.controller.refresh();
    await flush();
    rig.applyEvent(keyedHold());
    gate.resolve();
    await refreshing;
    await flush();
    rig.releaseRefresh();

    // The latch generation survived, so the hold press still sees this
    // page's own latch and stops it instead of keying a hold.
    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual([]);

    stop.resolve('accepted');
    await flush();
  });
});

import { describe, expect, it } from 'vitest';
import {
  ManagedTxController,
  type ManagedOperation,
  type PttOperation,
} from '../managed-controller';
import { projectManagedTx } from '../managed-state';
import { txClaim } from '../../../../semantic/rx-tx-surface';
import { ManagedTransmitError } from '$lib/transport/managed-transmit-client';
import type { ManagedTransmitDocument } from '$lib/types/managed-transmit';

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

async function flush(steps = 40) {
  for (let i = 0; i < steps; i += 1) await Promise.resolve();
}

type DocInput = {
  intent?: 'rx' | 'ptt' | 'transmit';
  observedPtt?: 'off' | 'on' | 'unknown';
  txReadback?: 'supported' | 'unsupported';
  releaseRequired?: boolean;
};

function makeDoc(input: DocInput = {}): ManagedTransmitDocument {
  return {
    schemaVersion: 1,
    sampledAt: '2026-12-24T00:00:00.000Z',
    managedTransmit: {
      status: 'available',
      intent: input.intent === 'ptt'
        ? { kind: 'ptt', owner: 'mor5766-test' }
        : input.intent === 'transmit'
          ? { kind: 'transmit' }
          : { kind: 'rx' },
      releaseRequired: input.releaseRequired ?? false,
      lastError: null,
      notice: null,
      txReadback: input.txReadback ?? 'supported',
      lastActuation: null,
      abortErrors: [],
      tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
    },
    txObservation: { observedPtt: input.observedPtt ?? 'off' },
  };
}

const isSettlingRx = (doc: ManagedTransmitDocument): boolean =>
  doc.managedTransmit.status === 'available'
  && doc.managedTransmit.intent.kind === 'rx'
  && !doc.managedTransmit.releaseRequired
  && (doc.txObservation.observedPtt === 'off'
    || (doc.managedTransmit.txReadback ?? 'supported') === 'unsupported');

/** One rig for the refresh-debt and key-count holes: real controller, real
 * claim projection, a station whose reads the test gates and whose answers
 * the test holds back with deferred promises. */
function createRig() {
  let doc = makeDoc();
  let stale = false;
  let revision = 0;
  let pendingDoc: ManagedTransmitDocument | null = null;
  let keyUnconfirmed = false;
  let keyAnswered = false;
  let keyAnsweredAt = -1;
  let holdRefresh = false;
  const refreshGates: Array<() => void> = [];
  const held = new Map<PttOperation | ManagedOperation, Promise<Outcome>>();
  const queuedAnswers = new Map<PttOperation | ManagedOperation, Promise<Outcome>[]>();
  const takeQueued = (operation: PttOperation | ManagedOperation): Promise<Outcome> | undefined => {
    const list = queuedAnswers.get(operation);
    if (list === undefined || list.length === 0) return undefined;
    const answer = list.shift()!;
    if (list.length === 0) queuedAnswers.delete(operation);
    return answer;
  };
  const pttCalls: PttOperation[] = [];
  const submitCalls: ManagedOperation[] = [];
  let stopNotices = 0;
  let answeredCalls = 0;
  let clearedCalls = 0;

  const applyKey = (operation: PttOperation | ManagedOperation): void => {
    if (operation === 'ptt_on' || operation === 'transmit_on') {
      doc = makeDoc({
        intent: operation === 'ptt_on' ? 'ptt' : 'transmit',
        observedPtt: 'on',
        txReadback: doc.managedTransmit.status === 'available'
          ? (doc.managedTransmit.txReadback ?? 'supported')
          : 'supported',
        releaseRequired: true,
      });
    } else {
      doc = makeDoc({
        txReadback: doc.managedTransmit.status === 'available'
          ? (doc.managedTransmit.txReadback ?? 'supported')
          : 'supported',
      });
    }
  };

  const dependencies = {
    snapshot: () => {
      if (keyUnconfirmed && keyAnswered && !stale && isSettlingRx(doc) && revision > keyAnsweredAt) {
        keyUnconfirmed = false;
      }
      return projectManagedTx(doc, stale, null, false, keyUnconfirmed);
    },
    refresh: async () => {
      if (holdRefresh) await new Promise<void>((resolve) => { refreshGates.push(resolve); });
      if (pendingDoc !== null) {
        doc = pendingDoc;
        pendingDoc = null;
      }
      stale = false;
      revision += 1;
    },
    invalidate: () => {
      stale = true;
    },
    noteKeySent: () => {
      keyUnconfirmed = true;
      keyAnswered = false;
    },
    noteKeyAnswered: () => {
      keyUnconfirmed = true;
      keyAnswered = true;
      keyAnsweredAt = revision;
      answeredCalls += 1;
    },
    clearKeyClaim: () => {
      keyUnconfirmed = false;
      keyAnswered = false;
      clearedCalls += 1;
    },
    isRefusal: (error: unknown) => error instanceof ManagedTransmitError,
    sendPtt: async (operation: PttOperation): Promise<Outcome> => {
      pttCalls.push(operation);
      const queued = takeQueued(operation);
      if (queued !== undefined) {
        const outcome = await queued;
        if (outcome === 'accepted') applyKey(operation);
        return outcome;
      }
      const heldAnswer = held.get(operation);
      if (heldAnswer !== undefined) {
        held.delete(operation);
        const outcome = await heldAnswer;
        if (outcome === 'accepted') applyKey(operation);
        return outcome;
      }
      applyKey(operation);
      return 'accepted';
    },
    submit: async (operation: ManagedOperation): Promise<Outcome> => {
      submitCalls.push(operation);
      const queued = takeQueued(operation);
      if (queued !== undefined) {
        const outcome = await queued;
        if (outcome === 'accepted') applyKey(operation);
        return outcome;
      }
      const heldAnswer = held.get(operation);
      if (heldAnswer !== undefined) {
        held.delete(operation);
        const outcome = await heldAnswer;
        if (outcome === 'accepted') applyKey(operation);
        return outcome;
      }
      applyKey(operation);
      return 'accepted';
    },
    onLatchRefusal: () => {},
    onStopFailed: () => {
      stopNotices += 1;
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
    notices: () => stopNotices,
    keyAnswered: () => answeredCalls,
    keyClears: () => clearedCalls,
    isKeyClaimed: () => keyUnconfirmed,
    hold: (operation: PttOperation | ManagedOperation, answer: Promise<Outcome>) => {
      held.set(operation, answer);
    },
    queue: (operation: PttOperation | ManagedOperation, ...answers: Promise<Outcome>[]) => {
      const list = queuedAnswers.get(operation) ?? [];
      list.push(...answers);
      queuedAnswers.set(operation, list);
    },
    showFresh: (input: DocInput = {}) => {
      doc = makeDoc(input);
      pendingDoc = null;
      stale = false;
      revision += 1;
    },
    emitOnRefresh: (input: DocInput) => {
      pendingDoc = makeDoc(input);
    },
    holdRefresh: (value: boolean) => {
      holdRefresh = value;
      if (!value) {
        const gates = refreshGates.splice(0);
        for (const release of gates) release();
      }
    },
  };
}

describe('MOR-5766 hole 1: a read started before the press and stop clears no debt', () => {
  it('hold: a stale receive answering between the stop and its failure keeps the hold debt', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    // A read requested while the server was idle, still on its way.
    rig.emitOnRefresh({});
    rig.holdRefresh(true);
    const staleRead = rig.controller.refresh();
    await flush();

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['force_off']);

    // The old read answers "receive" after the stop started.
    rig.holdRefresh(false);
    await staleRead;
    await flush();

    // The station is still keyed: the read after the failure shows the hold.
    rig.emitOnRefresh({ intent: 'ptt', observedPtt: 'on', releaseRequired: true });
    stop.resolve('rejected');
    await flush();

    expect(rig.notices()).toBe(1);
    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
  });

  it('latch: a stale receive answering between the stop and its failure keeps the latch debt', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    rig.emitOnRefresh({});
    rig.holdRefresh(true);
    const staleRead = rig.controller.refresh();
    await flush();

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    rig.holdRefresh(false);
    await staleRead;
    await flush();

    rig.emitOnRefresh({ intent: 'transmit', observedPtt: 'on', releaseRequired: true });
    stop.resolve('rejected');
    await flush();

    expect(rig.notices()).toBe(1);
    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
  });
});

describe('MOR-7129: a repeated read that still owes the release keeps both stop debts', () => {
  it('fresh rx with releaseRequired keeps the latch and the hold debt; the next press stops again', async () => {
    // Latch half: stop unanswered, the repeated read owes the release.
    // PTT reads off, so the owed release — not the observed keying — keeps the debt.
    const latch = createRig();
    latch.controller.transmitOn();
    await flush();
    const latchStop = deferred<Outcome>();
    latch.hold('force_off', latchStop.promise);
    void latch.controller.forceOff();
    await flush();
    expect(latch.submitCalls).toEqual(['transmit_on', 'force_off']);

    latch.emitOnRefresh({ intent: 'rx', observedPtt: 'off', releaseRequired: true });
    await latch.controller.refresh();
    await flush();

    latch.controller.pttOn();
    await flush();
    expect(latch.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(latch.pttCalls).toEqual([]);
    latchStop.resolve('accepted');
    await flush();

    // Hold half: the same read, and the lifting finger repeats the stop.
    const hold = createRig();
    hold.controller.pttOn();
    await flush();
    const holdStop = deferred<Outcome>();
    hold.hold('force_off', holdStop.promise);
    void hold.controller.forceOff();
    await flush();
    expect(hold.submitCalls).toEqual(['force_off']);

    hold.emitOnRefresh({ intent: 'rx', observedPtt: 'off', releaseRequired: true });
    await hold.controller.refresh();
    await flush();

    await hold.controller.pttOff();
    expect(hold.pttCalls).toEqual(['ptt_on', 'ptt_off']);
    expect(hold.submitCalls).toEqual(['force_off']);
    holdStop.resolve('accepted');
    await flush();
  });

  it('fresh momentary transmission owing the release clears the latch debt; the next press keys, never stops', async () => {
    // Own latch stopped, its answer lost; the fresh document shows somebody
    // else's momentary transmission (an active PTT always owes the release).
    // The latch debt is gone, so the next press sends no `force_off`.
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();
    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    rig.emitOnRefresh({ intent: 'ptt', observedPtt: 'on', releaseRequired: true });
    await rig.controller.refresh();
    await flush();

    rig.controller.pttOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
    stop.resolve('accepted');
    await flush();
  });
});

describe('MOR-5766 hole 2: one claim for overlapping own keys', () => {
  it('refusal of 1 with 2 in flight on stale data: still uncertain', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    rig.queue('transmit_on', key1.promise, key2.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on']);

    key1.resolve('rejected');
    await flush();

    expect(rig.keyClears()).toBe(0);
    expect(rig.isKeyClaimed()).toBe(true);

    rig.controller.invalidate();
    const state = rig.controller.snapshot();
    expect(state.txRisk).toBe('uncertain');
    expect(txClaim(state)).toBe('owed');

    key2.resolve('accepted');
    await flush();
  });

  it('acceptance of 1, a fresh receive, 2 in flight: still uncertain', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    rig.queue('transmit_on', key1.promise, key2.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();
    rig.controller.transmitOn();
    await flush();

    key1.resolve('accepted');
    await flush();
    expect(rig.keyAnswered()).toBe(0);

    rig.showFresh({});
    await rig.controller.refresh();
    expect(rig.isKeyClaimed()).toBe(true);

    key2.resolve('accepted');
    await flush();
  });

  it('both settled, a later fresh receive: claim ended', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    rig.queue('transmit_on', key1.promise, key2.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();
    rig.controller.transmitOn();
    await flush();

    key1.resolve('accepted');
    await flush();
    key2.resolve('accepted');
    await flush();

    expect(rig.keyAnswered()).toBe(1);
    expect(rig.keyClears()).toBe(0);
    expect(rig.isKeyClaimed()).toBe(true);

    rig.showFresh({});
    await rig.controller.refresh();
    expect(rig.isKeyClaimed()).toBe(false);
  });

  it('1 accepted, 2 refused: uncertain until a fresh receive', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    rig.queue('transmit_on', key1.promise, key2.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();
    rig.controller.transmitOn();
    await flush();

    key1.resolve('accepted');
    await flush();
    key2.resolve('rejected');
    await flush();

    expect(rig.keyClears()).toBe(0);
    expect(rig.isKeyClaimed()).toBe(true);

    rig.showFresh({});
    await rig.controller.refresh();
    expect(rig.isKeyClaimed()).toBe(false);
  });

  it('transmit_on 1 refused with ptt_on 2 in flight: still uncertain', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    rig.hold('transmit_on', key1.promise);
    rig.hold('ptt_on', key2.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();
    rig.controller.pttOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);

    key1.resolve('rejected');
    await flush();

    expect(rig.keyClears()).toBe(0);
    expect(rig.isKeyClaimed()).toBe(true);

    key2.resolve('accepted');
    await flush();
    expect(rig.keyAnswered()).toBe(1);
    expect(rig.isKeyClaimed()).toBe(true);
  });

  it('releaseSession with a key in flight: the late answer still settles once', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.releaseSession();

    key.resolve('accepted');
    await flush();

    expect(rig.keyAnswered()).toBe(1);
    expect(rig.keyClears()).toBe(0);
  });

  it('abandonSession with a key in flight: the late answer still settles once', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);

    rig.controller.transmitOn();
    await flush();
    rig.controller.abandonSession();

    key.resolve('accepted');
    await flush();

    expect(rig.keyAnswered()).toBe(1);
    expect(rig.keyClears()).toBe(0);
  });

  it('dispose with a key in flight: the late answer still settles once', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);

    rig.controller.transmitOn();
    await flush();
    rig.controller.dispose();

    key.resolve('accepted');
    await flush();

    expect(rig.keyAnswered()).toBe(1);
    expect(rig.keyClears()).toBe(0);
  });
});

describe('MOR-5766 hole 3: a receive read while an own key is unanswered clears no debt', () => {
  it('hold: ptt_on slow, stop fails, refresh reads receive — lifting the finger still sends ptt_off', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['force_off']);

    // The key has not reached the station yet: the refresh after the
    // failed stop truthfully reads receive, but the key is still on its
    // way, so the hold debt stays.
    rig.emitOnRefresh({});
    stop.resolve('rejected');
    await flush();
    expect(rig.notices()).toBe(1);

    await rig.controller.pttOff();
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
    key.resolve('rejected');
    await flush();
  });

  it('latch: transmit_on unanswered, stop fails, refresh reads receive — the next press stops, not keys', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    rig.emitOnRefresh({});
    stop.resolve('rejected');
    await flush();
    expect(rig.notices()).toBe(1);

    rig.controller.pttOn();
    await flush();

    expect(rig.pttCalls).toEqual([]);
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    key.resolve('rejected');
    await flush();
  });

  it('latch: transmit_on refused after its failed stop — the settle re-reads and the next press keys', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();

    rig.emitOnRefresh({});
    stop.resolve('rejected');
    await flush();
    expect(rig.notices()).toBe(1);

    // The station is in receive and the refused key settles last: the
    // settle re-reads, the debt goes, the next press keys at once.
    rig.emitOnRefresh({});
    key.resolve('rejected');
    await flush();

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });
});

describe('MOR-5766 hole 4: a stop accepted while ptt_on is unanswered keeps the hold debt', () => {
  it('hold: finger lifted after the late key was answered — ptt_off sent once, after ptt_on', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    // UNKEY overtakes the slow key on the fast socket and is accepted
    // while the station is still idle.
    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['force_off']);

    stop.resolve('accepted');
    await flush();

    // The late key arrives and keys the station after the accepted stop.
    key.resolve('accepted');
    await flush();

    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
  });

  it('hold: finger lifted before the late key was answered — ptt_off sent once, after ptt_on', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['force_off']);

    stop.resolve('accepted');
    await flush();

    // The finger lifts while the key is still on its way: the debt the
    // accepted stop must not have cleared sends ptt_off.
    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);

    key.resolve('accepted');
    await flush();
  });

  it('control: key answered before the stop, stop accepted — lifting the finger sends no ptt_off', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['force_off']);

    stop.resolve('accepted');
    await flush();

    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });
});

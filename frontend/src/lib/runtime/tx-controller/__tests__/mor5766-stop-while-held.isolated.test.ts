import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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

/** One rig for every MOR-5766 case: real controller, real projection, a
 * station whose answers the test holds back with deferred promises. */
function createRig() {
  let doc = makeDoc();
  let stale = false;
  let revision = 0;
  let pendingDoc: ManagedTransmitDocument | null = null;
  let failReads = false;
  let freezeDoc = false;
  let keyUnconfirmed = false;
  let keyAnswered = false;
  let keyAnsweredAt = -1;
  let audioOpen = false;
  let audioDiedHandler: (() => void) | null = null;
  const held = new Map<PttOperation | ManagedOperation, Promise<Outcome>>();
  /** Fourth pass: several answers for one operation, taken in send order. */
  const queuedAnswers = new Map<PttOperation | ManagedOperation, Promise<Outcome>[]>();
  const takeQueued = (operation: PttOperation | ManagedOperation): Promise<Outcome> | undefined => {
    const list = queuedAnswers.get(operation);
    if (list === undefined || list.length === 0) return undefined;
    const answer = list.shift()!;
    if (list.length === 0) queuedAnswers.delete(operation);
    return answer;
  };
  /** Fourth pass: a microphone that stays shut until the test opens it. */
  let micGate: { promise: Promise<string | null>; resolve: (value: string | null) => void } | null = null;
  const pttCalls: PttOperation[] = [];
  const submitCalls: ManagedOperation[] = [];
  let stopNotices = 0;
  let refusals = 0;
  const linkRefusals: string[] = [];
  let invalidations = 0;
  let keyNotes = 0;
  let keyClears = 0;
  let holdRevision = false;

  const applyKey = (operation: PttOperation | ManagedOperation): void => {
    if (freezeDoc) return;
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
      if (failReads) {
        stale = true;
        invalidations += 1;
        return;
      }
      if (pendingDoc !== null) {
        doc = pendingDoc;
        pendingDoc = null;
      }
      stale = false;
      if (!holdRevision) revision += 1;
    },
    invalidate: () => {
      stale = true;
      invalidations += 1;
    },
    noteKeySent: () => {
      keyUnconfirmed = true;
      keyAnswered = false;
      keyNotes += 1;
    },
    noteKeyAnswered: () => {
      keyUnconfirmed = true;
      keyAnswered = true;
      keyAnsweredAt = revision;
    },
    clearKeyClaim: () => {
      keyUnconfirmed = false;
      keyAnswered = false;
      keyClears += 1;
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
    // A start dropped because the radio link went away (MOR-6111) has its own notice.
    onRadioLinkRefusal: (operation: 'ptt_on' | 'transmit_on') => {
      linkRefusals.push(operation);
    },
    onLatchRefusal: () => {
      refusals += 1;
    },
    onStopFailed: () => {
      stopNotices += 1;
    },
    setTot: async () => {},
    startAudio: async () => {
      if (micGate !== null) await micGate.promise;
      audioOpen = true;
      return null;
    },
    stopLocalAudio: () => {
      audioOpen = false;
    },
    onAudioDied: (handler: () => void) => {
      audioDiedHandler = handler;
      return () => {
        audioDiedHandler = null;
      };
    },
  };

  const controller = new ManagedTxController(dependencies);
  return {
    controller,
    pttCalls,
    submitCalls,
    notices: () => stopNotices,
    refusals: () => refusals,
    linkRefusals: () => linkRefusals,
    invalidations: () => invalidations,
    keyNotes: () => keyNotes,
    keyClears: () => keyClears,
    isAudioOpen: () => audioOpen,
    isKeyClaimed: () => keyUnconfirmed,
    audioDied: () => audioDiedHandler?.(),
    hold: (operation: PttOperation | ManagedOperation, answer: Promise<Outcome>) => {
      held.set(operation, answer);
    },
    queue: (operation: PttOperation | ManagedOperation, ...answers: Promise<Outcome>[]) => {
      const list = queuedAnswers.get(operation) ?? [];
      list.push(...answers);
      queuedAnswers.set(operation, list);
    },
    holdMic: () => {
      if (micGate !== null) return;
      let resolve!: (value: string | null) => void;
      const promise = new Promise<string | null>((res) => {
        resolve = res;
      });
      micGate = { promise, resolve };
    },
    releaseMic: () => {
      micGate?.resolve(null);
      micGate = null;
    },
    failReads: (value: boolean) => {
      failReads = value;
    },
    freezeDoc: (value: boolean) => {
      freezeDoc = value;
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
    /** A read that started before the key applies after it, without moving
     * the revision past the arming — it must not end the key claim. */
    applyPreKeyRead: (input: DocInput = {}) => {
      doc = makeDoc(input);
      stale = false;
    },
    /** The staged document applies through the next refresh without moving
     * the revision (a read that started before the key). */
    refreshWithoutRevision: async (input: DocInput = {}) => {
      pendingDoc = makeDoc(input);
      holdRevision = true;
      try {
        await controller.refresh();
      } finally {
        holdRevision = false;
      }
    },
  };
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('MOR-5766.1 a lost stop of an own hold still ends it (ptt_off)', () => {
  it('fault: hold, refused stop, release sends ptt_off', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();

    stop.resolve('rejected');
    await flush();
    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
  });

  it('fault: microphone lost while holding, automatic stop lost, release sends ptt_off', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();
    expect(rig.isAudioOpen()).toBe(true);

    const stop = deferred<Outcome>();
    rig.hold('ptt_off', stop.promise);
    rig.audioDied();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);

    stop.resolve('rejected');
    await flush();
    expect(rig.isAudioOpen()).toBe(false);
    await rig.controller.pttOff();

    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off', 'ptt_off']);
    expect(rig.submitCalls).toEqual([]);
  });

  it('fault: microphone lost while holding, session release sends ptt_off', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.hold('ptt_off', stop.promise);
    rig.audioDied();
    await flush();

    stop.resolve('rejected');
    await flush();
    await rig.controller.releaseSession();
    await vi.advanceTimersByTimeAsync(600);

    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off', 'ptt_off']);
  });

  it('normal: a hold ends with exactly one ptt_off and no force_off', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();
    await rig.controller.pttOff();

    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
    expect(rig.submitCalls).toEqual([]);
    expect(rig.notices()).toBe(0);
  });

  it('must not: a confirmed stop is not repeated by the release', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    stop.resolve('accepted');
    await flush();

    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('must not: a failed stop with no hold sends nothing on release', async () => {
    const rig = createRig();
    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    stop.resolve('rejected');
    await flush();
    expect(rig.notices()).toBe(1);

    rig.controller.pttOn();
    await flush();
    await rig.controller.pttOff();

    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
    expect(rig.submitCalls).toEqual(['force_off']);
  });

  it('must not: pttOff with no hold after a failed own-latch UNKEY sends nothing more', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    stop.resolve('rejected');
    await flush();
    expect(rig.notices()).toBe(1);

    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
  });
});

describe('MOR-5766.2 every UNKEY press sends its own stop; old answers keep newer state', () => {
  it('an old accepted stop keeps a newer unconfirmed stop (press still stops)', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();

    const stopA = deferred<Outcome>();
    rig.hold('force_off', stopA.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    rig.showFresh();
    await rig.controller.refresh();

    rig.controller.transmitOn();
    await flush();

    const stopB = deferred<Outcome>();
    rig.hold('force_off', stopB.promise);
    rig.controller.pttOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on', 'force_off']);

    stopA.resolve('accepted');
    await flush();

    rig.controller.pttOn();
    await flush();
    expect(rig.submitCalls).toEqual(
      ['transmit_on', 'force_off', 'transmit_on', 'force_off', 'force_off'],
    );
    expect(rig.pttCalls).toEqual([]);

    stopB.resolve('accepted');
    await flush();

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('every UNKEY press sends its own force_off while the first is unanswered, one notice each at most', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();

    const stopA = deferred<Outcome>();
    rig.hold('force_off', stopA.promise);
    void rig.controller.forceOff();
    await flush();

    const stopB = deferred<Outcome>();
    rig.hold('force_off', stopB.promise);
    void rig.controller.forceOff();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);

    await vi.advanceTimersByTimeAsync(2000);
    expect(rig.notices()).toBe(2);

    stopA.resolve('rejected');
    stopB.resolve('accepted');
    await flush();
    expect(rig.notices()).toBe(2);
  });

  it('normal: a latch ends with exactly one force_off and no notice', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.notices()).toBe(0);
  });

  it('must not: a foreign transmission never becomes an own unconfirmed stop', async () => {
    const rig = createRig();
    rig.showFresh({ intent: 'transmit', observedPtt: 'on', releaseRequired: true });

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    stop.resolve('rejected');
    await flush();
    expect(rig.notices()).toBe(1);

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });
});

describe('MOR-5766.3 a late transmit_on answer stops the latch it may have made', () => {
  it('fault: accepted after the stop, idle page stops it once more, silently', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    key.resolve('accepted');
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.notices()).toBe(0);
    expect(rig.keyNotes()).toBe(1);
    // An accepted stop does not confirm the radio: with reads failing the
    // claim stays until a receive applied after the answer ends it.
    expect(rig.keyClears()).toBe(0);
    expect(rig.isKeyClaimed()).toBe(true);

    rig.failReads(false);
    rig.showFresh();
    await rig.controller.refresh();
    expect(rig.isKeyClaimed()).toBe(false);
  });

  it('must not: a session release while transmit_on is unanswered sends nothing when it later settles', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();

    await rig.controller.releaseSession();

    key.resolve('accepted');
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on']);
    expect(rig.pttCalls).toEqual([]);
    expect(rig.notices()).toBe(0);
  });

  it('must not: a late transmit_on the station refused (403) sends no stop', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();

    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    key.reject(new ManagedTransmitError('radio_refused', 403));
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.isKeyClaimed()).toBe(false);
    expect(rig.notices()).toBe(0);
  });

  it('fault: a late transmit_on lost without a readable answer (network error) is stopped once', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();

    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    key.reject(new Error('network'));
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.notices()).toBe(0);
    expect(rig.isKeyClaimed()).toBe(true);
  });

  it('fault: with a newer own press active, no new command; its end settles the late latch', async () => {
    const rig = createRig();
    const keyA = deferred<Outcome>();
    rig.hold('transmit_on', keyA.promise);
    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();

    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on']);

    keyA.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on']);

    rig.controller.pttOn();
    await flush();
    await rig.controller.pttOff();
    expect(rig.submitCalls).toEqual(
      ['transmit_on', 'force_off', 'transmit_on', 'force_off'],
    );

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('normal: a timely latch sends exactly one transmit_on and one force_off', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    await rig.controller.forceOff();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.notices()).toBe(0);
  });

  it('must not: a refused late key sends nothing', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();

    key.resolve('rejected');
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.isKeyClaimed()).toBe(false);
  });

  it('fault: late key accepted while its overtaking stop is unanswered sends a second stop', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    const stopA = deferred<Outcome>();
    rig.hold('force_off', stopA.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    const stopB = deferred<Outcome>();
    rig.hold('force_off', stopB.promise);
    key.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);

    // The older stop's late answer must not clear the second stop's debt.
    stopA.resolve('accepted');
    await flush();
    expect(rig.notices()).toBe(0);

    rig.controller.pttOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);

    stopB.resolve('accepted');
    await flush();

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('fault: late key accepted but its late stop fails: one notice, next press stops', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('transmit_on', key.promise);
    rig.controller.transmitOn();
    await flush();

    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    const lateStop = deferred<Outcome>();
    rig.hold('force_off', lateStop.promise);
    key.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);

    lateStop.resolve('rejected');
    await flush();
    expect(rig.notices()).toBe(1);

    rig.controller.pttOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
  });
});

describe('MOR-5766.4 a key with no readable answer reads uncertain while stale', () => {
  it('fault: read lost, key accepted, stale page shows uncertain and UNKEY', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.freezeDoc(true);
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    rig.failReads(true);
    key.resolve('accepted');
    await flush();

    const state = rig.controller.snapshot();
    expect(state.fresh).toBe(false);
    expect(state.txRisk).toBe('uncertain');
    expect(txClaim(state)).toBe('owed');
    expect(rig.keyNotes()).toBe(1);
  });

  it('normal: fresh keyed data read exactly as before (confirmed TX)', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();

    const state = rig.controller.snapshot();
    expect(state.fresh).toBe(true);
    expect(state.txRisk).toBe('confirmed-on');
    expect(txClaim(state)).toBe('on-air');
  });

  it('fault: while the key is unanswered no document ends it; the answer arms the ending', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.isKeyClaimed()).toBe(true);

    // A positive receive that lands before the answer must not end it.
    rig.showFresh();
    expect(rig.isKeyClaimed()).toBe(true);
    expect(txClaim(rig.controller.snapshot())).toBe('none');

    key.resolve('accepted');
    await flush();
    expect(rig.isKeyClaimed()).toBe(true);

    rig.showFresh();
    await rig.controller.refresh();
    expect(rig.isKeyClaimed()).toBe(false);
  });

  it('fault: with no document at all a sent key reads uncertain, never confirmed', async () => {
    const uncertain = projectManagedTx(null, true, null, false, true);
    expect(uncertain.txRisk).toBe('uncertain');
    expect(uncertain.radioTx).toBe('unknown');
    expect(txClaim(uncertain)).toBe('owed');

    const calm = projectManagedTx(null, true, null, false, false);
    expect(calm.txRisk).toBe('none');
    expect(txClaim(calm)).toBe('none');
  });

  it('must not: a refused key leaves no claim on stale data', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.freezeDoc(true);
    rig.controller.pttOn();
    await flush();

    rig.failReads(true);
    rig.controller.invalidate();
    key.resolve('rejected');
    await flush();

    const state = rig.controller.snapshot();
    expect(state.fresh).toBe(false);
    expect(state.txRisk).toBe('none');
    expect(txClaim(state)).toBe('none');
    expect(rig.isKeyClaimed()).toBe(false);
  });

  it('must not: a page that sent nothing shows no claim on stale data', async () => {
    const rig = createRig();
    rig.showFresh();
    rig.failReads(true);
    await rig.controller.refresh();

    const state = rig.controller.snapshot();
    expect(state.fresh).toBe(false);
    expect(state.txRisk).toBe('none');
    expect(txClaim(state)).toBe('none');
  });

  it('the claim ends on confirmed receive and on a pre-key read it survives', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.freezeDoc(true);
    rig.controller.pttOn();
    await flush();
    rig.failReads(true);
    key.resolve('accepted');
    await flush();
    expect(txClaim(rig.controller.snapshot())).toBe('owed');

    rig.failReads(false);
    await rig.refreshWithoutRevision();
    expect(rig.isKeyClaimed()).toBe(true);
    expect(txClaim(rig.controller.snapshot())).toBe('none');

    rig.failReads(false);
    rig.emitOnRefresh({});
    await rig.controller.refresh();

    expect(rig.isKeyClaimed()).toBe(false);
    rig.failReads(true);
    await rig.controller.refresh();
    expect(txClaim(rig.controller.snapshot())).toBe('none');
  });

  it('a radio without TX readback shows uncertain while stale, its fresh facts decide', async () => {
    const rig = createRig();
    rig.showFresh({ txReadback: 'unsupported' });
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.freezeDoc(true);
    rig.controller.pttOn();
    await flush();
    rig.failReads(true);
    key.resolve('accepted');
    await flush();

    expect(rig.controller.snapshot().txRisk).toBe('uncertain');
    expect(txClaim(rig.controller.snapshot())).toBe('owed');

    rig.failReads(false);
    rig.emitOnRefresh({ txReadback: 'unsupported' });
    await rig.controller.refresh();
    expect(txClaim(rig.controller.snapshot())).toBe('none');
  });

  it('fault: ptt_on lost without a readable answer after an accepted stop, reads fail or are stale: still uncertain', async () => {
    const rig = createRig();
    const key = deferred<Outcome>();
    rig.hold('ptt_on', key.promise);
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    // The hold's stop is answered first, so a debt is set while the key
    // is still unanswered.
    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    stop.resolve('accepted');
    await flush();

    // The key is lost without a readable answer: it may still have keyed,
    // so the last key's settle must not re-read the stop's receive away.
    // A hold sends no late stop; the claim just stays.
    key.reject(new Error('network'));
    await flush();
    expect(rig.isKeyClaimed()).toBe(true);
    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);

    // Failing reads, then stale data, keep the uncertain claim.
    rig.failReads(true);
    await rig.controller.refresh();
    expect(rig.isKeyClaimed()).toBe(true);
    const state = rig.controller.snapshot();
    expect(state.fresh).toBe(false);
    expect(state.txRisk).toBe('uncertain');
    expect(txClaim(state)).toBe('owed');

    // The next ordinary receive applied after the answer ends it.
    rig.failReads(false);
    rig.showFresh();
    await rig.controller.refresh();
    expect(rig.isKeyClaimed()).toBe(false);
  });
});

describe('MOR-5766.5 an unanswered stop still feeds the failed line, once', () => {
  it('fault: no answer inside the bound shows the failed line and stale data', async () => {
    const rig = createRig();
    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff();
    await flush();
    expect(rig.notices()).toBe(0);

    await vi.advanceTimersByTimeAsync(2000);

    expect(rig.notices()).toBe(1);
    expect(rig.controller.snapshot().fresh).toBe(false);

    stop.resolve('accepted');
    await flush();
    expect(rig.notices()).toBe(1);
    expect(rig.submitCalls).toEqual(['force_off']);

    // MOR-7129: in the app the host re-reads this stale stop, so the test
    // hands it a fresh document; the stop assertions above stay as they are.
    rig.showFresh();
    expect(rig.submitCalls).toEqual(['force_off']);
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('normal: an answered stop shows nothing even past the bound', async () => {
    const rig = createRig();
    await rig.controller.forceOff();
    await vi.advanceTimersByTimeAsync(5000);

    expect(rig.notices()).toBe(0);
    expect(rig.controller.snapshot().fresh).toBe(true);
  });

  it('must not: a repeated stop adds no second notice past the bound', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    rig.controller.pttOn();
    await flush();
    await rig.controller.pttOff();
    expect(rig.notices()).toBe(0);

    await vi.advanceTimersByTimeAsync(2000);
    expect(rig.notices()).toBe(1);
    expect(rig.controller.snapshot().fresh).toBe(false);
    stop.resolve('rejected');
    await flush();
    expect(rig.notices()).toBe(1);
  });

  it('must not: a foreign automatic stop stays silent past the bound', async () => {
    const rig = createRig();
    rig.showFresh({ intent: 'transmit', observedPtt: 'on', releaseRequired: true });

    const stop = deferred<Outcome>();
    rig.hold('force_off', stop.promise);
    void rig.controller.forceOff({ automatic: true });
    await flush();

    await vi.advanceTimersByTimeAsync(2000);

    expect(rig.notices()).toBe(0);
    expect(rig.controller.snapshot().fresh).toBe(false);
  });

  it('an automatic stop of an own hold still reports past the bound', async () => {
    const rig = createRig();
    rig.controller.pttOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.hold('ptt_off', stop.promise);
    rig.audioDied();
    await flush();

    await vi.advanceTimersByTimeAsync(2000);
    expect(rig.notices()).toBe(1);
  });
});

describe('MOR-6458 lost transmit audio stops only what this page owns', () => {
  const foreign: DocInput = { intent: 'ptt', observedPtt: 'on', releaseRequired: true };

  it('another holder, this page idle: nothing is sent', async () => {
    const rig = createRig();
    rig.showFresh(foreign);
    rig.audioDied();
    await flush();
    await vi.advanceTimersByTimeAsync(2000);
    expect(rig.submitCalls).toEqual([]);
    expect(rig.pttCalls).toEqual([]);
    expect(rig.notices()).toBe(0);
  });

  it('own key refused because another holds, then audio lost: no stop is sent', async () => {
    const rig = createRig();
    rig.showFresh(foreign);
    rig.queue('ptt_on', Promise.resolve('rejected'));
    rig.controller.pttOn();
    await flush();
    rig.audioDied();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.submitCalls).toEqual([]);
  });

  it('own hold still waiting for the microphone: nothing is sent and it never keys', async () => {
    const rig = createRig();
    rig.holdMic();
    rig.controller.pttOn();
    await flush();
    rig.audioDied();
    rig.releaseMic();
    await flush();
    expect(rig.pttCalls).toEqual([]);
    expect(rig.submitCalls).toEqual([]);
  });

  it('own lock: force_off is sent and the audio closes', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();
    rig.audioDied();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.isAudioOpen()).toBe(false);
  });

  it('own lock whose stop failed: lost audio sends force_off again', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();
    rig.queue('force_off', Promise.resolve('rejected'));
    rig.emitOnRefresh({ intent: 'transmit', observedPtt: 'on', releaseRequired: true });
    await rig.controller.forceOff();
    await flush();
    rig.audioDied();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
  });
});

describe('MOR-5766 fourth pass: two overlapping transmit_on hide each other', () => {
  it('a. the first answer arms the debt, the second late answer sends the stop', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    rig.queue('transmit_on', key1.promise, key2.promise);

    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on']);

    key1.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on']);

    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on', 'force_off']);

    key2.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(
      ['transmit_on', 'force_off', 'transmit_on', 'force_off', 'force_off'],
    );

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('b. the same answered the other way round: each answer still stops once', async () => {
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

    key2.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on']);

    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on', 'force_off']);

    key1.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(
      ['transmit_on', 'force_off', 'transmit_on', 'force_off', 'force_off'],
    );

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('c. three attempts answered in reverse order each get their stop', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    const key3 = deferred<Outcome>();
    rig.queue('transmit_on', key1.promise, key2.promise, key3.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();

    rig.controller.transmitOn();
    await flush();
    key1.resolve('accepted');
    await flush();
    await rig.controller.forceOff();

    rig.controller.transmitOn();
    await flush();
    key2.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(
      ['transmit_on', 'force_off', 'transmit_on', 'force_off', 'transmit_on'],
    );

    await rig.controller.forceOff();
    key3.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(
      ['transmit_on', 'force_off', 'transmit_on', 'force_off', 'transmit_on', 'force_off', 'force_off'],
    );

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('d. a refused second key sends no extra stop', async () => {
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
    await rig.controller.forceOff();

    key2.reject(new ManagedTransmitError('radio_refused', 403));
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on', 'force_off']);
    // An accepted key may still have keyed, so the refused key ends nothing:
    // the claim stays uncertain until a fresh receive (MOR-5766).
    expect(rig.isKeyClaimed()).toBe(true);
    expect(rig.notices()).toBe(0);

    rig.showFresh();
    await rig.controller.refresh();
    expect(rig.isKeyClaimed()).toBe(false);
  });

  it('e. a latch waiting for the microphone is dropped while the older key is in flight', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    rig.queue('transmit_on', key1.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    rig.holdMic();
    rig.controller.transmitOn();
    await flush();
    rig.controller.dropUnsentStart();
    expect(rig.linkRefusals()).toEqual(['transmit_on']);
    expect(rig.refusals()).toBe(0);

    rig.releaseMic();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    key1.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
  });

  it('f. a hold waiting for the microphone is dropped while the older key is in flight', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    rig.queue('transmit_on', key1.promise);

    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    rig.holdMic();
    rig.controller.pttOn();
    await flush();
    rig.controller.dropUnsentStart();
    expect(rig.linkRefusals()).toEqual(['ptt_on']);
    expect(rig.refusals()).toBe(0);

    rig.releaseMic();
    await flush();
    expect(rig.pttCalls).toEqual([]);

    key1.resolve('accepted');
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
  });

  it('g. normal: one transmit_on and one force_off', async () => {
    const rig = createRig();
    rig.controller.transmitOn();
    await flush();
    await rig.controller.forceOff();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.notices()).toBe(0);
  });
});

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

/** One rig for the slow-tap order: a station whose answers the test holds back. */
function createRig() {
  let doc = makeDoc();
  let stale = false;
  let revision = 0;
  let keyUnconfirmed = false;
  let keyAnswered = false;
  let keyAnsweredAt = -1;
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
    onStopFailed: () => {},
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
  };
}

describe('MOR-5766 slow second tap: pttOn, pttOff, pttOn in one task, ptt_off answered last', () => {
  it('accepted: ptt_on, ptt_off, ptt_on; the second hold keeps its claim; lifting the finger sends one ptt_off', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    const stop = deferred<Outcome>();
    rig.queue('ptt_on', key1.promise, key2.promise);
    rig.hold('ptt_off', stop.promise);

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    // The gesture's slow-tap path runs both synchronously in one task: the
    // old hold's release first, then the new press.
    void rig.controller.pttOff();
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off', 'ptt_on']);
    expect(rig.submitCalls).toEqual([]);

    key1.resolve('accepted');
    await flush();
    key2.resolve('accepted');
    await flush();

    expect(rig.keyClears()).toBe(0);
    expect(rig.keyAnswered()).toBe(1);
    expect(rig.isKeyClaimed()).toBe(true);

    stop.resolve('accepted');
    await flush();

    // The late stop answer settles nothing of the new hold: its key claim
    // stays, and no stop debt was cleared or armed.
    expect(rig.isKeyClaimed()).toBe(true);
    expect(rig.keyClears()).toBe(0);
    expect(rig.submitCalls).toEqual([]);

    // Lifting the finger sends exactly one ptt_off.
    await rig.controller.pttOff();
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off', 'ptt_on', 'ptt_off']);
  });

  it('failed: a late rejected ptt_off changes nothing observable of the new hold', async () => {
    const rig = createRig();
    const key1 = deferred<Outcome>();
    const key2 = deferred<Outcome>();
    const stop = deferred<Outcome>();
    rig.queue('ptt_on', key1.promise, key2.promise);
    rig.hold('ptt_off', stop.promise);

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    void rig.controller.pttOff();
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off', 'ptt_on']);
    expect(rig.submitCalls).toEqual([]);

    key1.resolve('accepted');
    await flush();
    key2.resolve('accepted');
    await flush();

    const before = rig.controller.snapshot();
    const claimBefore = txClaim(before);

    stop.resolve('rejected');
    await flush();

    // The late failed answer neither puts out the new key's lamp nor
    // clears or arms a stop debt of the new hold.
    expect(rig.controller.snapshot()).toEqual(before);
    expect(txClaim(rig.controller.snapshot())).toBe(claimBefore);
    expect(rig.isKeyClaimed()).toBe(true);
    expect(rig.keyClears()).toBe(0);
    expect(rig.submitCalls).toEqual([]);

    // Lifting the finger sends exactly one ptt_off.
    await rig.controller.pttOff();
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off', 'ptt_on', 'ptt_off']);
  });
});

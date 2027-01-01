import { describe, expect, it } from 'vitest';
import {
  LocalTxRefusal,
  ManagedTxController,
  type ManagedOperation,
  type ManagedTxDependencies,
  type PttOperation,
} from '../managed-controller';
import type { ManagedTxState } from '../managed-state';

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

async function flush() {
  for (let i = 0; i < 6; i += 1) await Promise.resolve();
}

function createFakeRig() {
  let state: ManagedTxState = {
    phase: 'idle',
    intent: null,
    radioTx: 'off',
    txRisk: 'none',
    fault: null,
    faultDetail: null,
    fresh: true,
    releaseRequired: false,
    configuredSeconds: 180,
    remainingMs: null,
    lastOperation: null,
  };
  let audioOpen = false;
  let nextStartAudio: Promise<string | null> | null = null;
  let nextTransmitOn: Promise<Outcome> | null = null;
  let nextForceOff: Promise<Outcome> | null = null;
  const pttCalls: PttOperation[] = [];
  const submitCalls: ManagedOperation[] = [];
  const refusals: unknown[] = [];
  // MOR-7129: whether the station answers that it has no transmit authority.
  let authorityUnavailable = false;

  const dependencies: ManagedTxDependencies = {
    snapshot: () => state,
    refresh: async () => {},
    invalidate: () => { state = { ...state, fresh: false }; },
    isAuthorityUnavailable: () => authorityUnavailable,
    sendPtt: async (operation) => {
      pttCalls.push(operation);
      const outcome: Outcome = 'accepted';
      state = operation === 'ptt_on'
        ? { ...state, intent: 'momentary', radioTx: 'on' }
        : { ...state, intent: null, radioTx: 'off' };
      return outcome;
    },
    submit: async (operation) => {
      submitCalls.push(operation);
      let outcome: Outcome = 'accepted';
      if (operation === 'transmit_on' && nextTransmitOn !== null) {
        const pending = nextTransmitOn;
        nextTransmitOn = null;
        outcome = await pending;
      } else if (operation === 'force_off' && nextForceOff !== null) {
        const pending = nextForceOff;
        nextForceOff = null;
        outcome = await pending;
      }
      if (outcome === 'accepted') {
        state = operation === 'transmit_on'
          ? { ...state, intent: 'latched', radioTx: 'on' }
          : { ...state, intent: null, radioTx: 'off' };
      }
      return outcome;
    },
    onLatchRefusal: (error) => { refusals.push(error); },
    setTot: async () => {},
    startAudio: async () => {
      if (nextStartAudio !== null) {
        const pending = nextStartAudio;
        nextStartAudio = null;
        const result = await pending;
        if (result === null) audioOpen = true;
        return result;
      }
      audioOpen = true;
      return null;
    },
    stopLocalAudio: () => { audioOpen = false; },
    onAudioDied: () => () => {},
  };

  const controller = new ManagedTxController(dependencies);
  return {
    controller,
    pttCalls,
    submitCalls,
    refusals,
    isAudioOpen: () => audioOpen,
    setState: (patch: Partial<ManagedTxState>) => { state = { ...state, ...patch }; },
    setAuthorityUnavailable: (value: boolean) => { authorityUnavailable = value; },
    holdAudioWith: (promise: Promise<string | null>) => { nextStartAudio = promise; },
    holdTransmitOnWith: (promise: Promise<Outcome>) => { nextTransmitOn = promise; },
    holdForceOffWith: (promise: Promise<Outcome>) => { nextForceOff = promise; },
  };
}

describe('ManagedTxController own-latch stop (MOR-6372)', () => {
  it('a. accepted latch with stale snapshot: pttOn() sends one force_off, no ptt_on, no refusal, closes mic', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);
    expect(rig.isAudioOpen()).toBe(true);

    rig.setState({ fresh: false });
    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
    expect(rig.refusals).toEqual([]);
    expect(rig.isAudioOpen()).toBe(false);
  });

  it('b. pttOn() then transmitOn() on an own latch: one force_off, no second transmit_on; after pttOff() transmitOn() works', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    rig.controller.pttOn();
    await flush();
    rig.controller.transmitOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual([]);

    await rig.controller.pttOff();
    rig.controller.transmitOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on']);
  });

  it('c. submit unanswered, press: force_off is sent at once', async () => {
    const rig = createFakeRig();
    const txOn = deferred<Outcome>();
    rig.holdTransmitOnWith(txOn.promise);

    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
  });

  it('e. microphone still opening: pttOn() starts a hold as today', async () => {
    const rig = createFakeRig();
    const audio = deferred<string | null>();
    rig.holdAudioWith(audio.promise);

    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual([]);

    rig.controller.pttOn();
    audio.resolve(null);
    await flush();

    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.submitCalls).toEqual([]);
  });

  it('f. no own latch, fresh snapshot with another transmission: pttOn() sends ptt_on, never force_off (MOR-7129: a press needs a fresh snapshot, so the foreign-latch setup is fresh)', async () => {
    const rig = createFakeRig();
    rig.setState({ fresh: true, intent: 'latched' });

    rig.controller.pttOn();
    await flush();

    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.submitCalls).toEqual([]);
  });

  it('g. latch answered, stopped, then a new hold: no force_off reaches the new hold', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    rig.controller.pttOn();
    await flush();
    await rig.controller.pttOff();

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('h. the first force_off throws: the next press sends force_off again and no ptt_on', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);
    rig.controller.pttOn();
    await flush();
    firstStop.reject(new Error('network'));
    await flush();

    const retryStop = deferred<Outcome>();
    rig.holdForceOffWith(retryStop.promise);
    await rig.controller.pttOff();
    retryStop.reject(new Error('network'));
    await flush();

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
  });

  it('i. after an accepted stop the next press is a normal hold', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);
    rig.controller.pttOn();
    await flush();
    firstStop.reject(new Error('network'));
    await flush();

    const retryStop = deferred<Outcome>();
    rig.holdForceOffWith(retryStop.promise);
    await rig.controller.pttOff();
    retryStop.reject(new Error('network'));
    await flush();

    rig.controller.pttOn();
    await flush();
    await rig.controller.pttOff();

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('j. a failed stop, then a fresh snapshot with nothing transmitting: the next press is a normal hold', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);
    rig.controller.pttOn();
    await flush();
    firstStop.reject(new Error('network'));
    await flush();

    const retryStop = deferred<Outcome>();
    rig.holdForceOffWith(retryStop.promise);
    await rig.controller.pttOff();
    retryStop.reject(new Error('network'));
    await flush();

    rig.setState({ fresh: true, intent: null });
    await rig.controller.refresh();
    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('o. own accepted latch, then newer fresh snapshot with intent momentary: pttOn() sends ptt_on, not force_off', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    rig.setState({ fresh: true, intent: 'momentary' });
    await rig.controller.refresh();
    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
  });

  it('p. while a stop is unanswered the next press sends force_off again and no ptt_on; after accepted the next press is a hold with open audio', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.holdForceOffWith(stop.promise);
    rig.controller.pttOn();
    await flush();

    const retryStop = deferred<Outcome>();
    rig.holdForceOffWith(retryStop.promise);
    await rig.controller.pttOff();

    const secondStop = deferred<Outcome>();
    rig.holdForceOffWith(secondStop.promise);
    rig.controller.pttOn();
    await flush();

    const secondRetryStop = deferred<Outcome>();
    rig.holdForceOffWith(secondRetryStop.promise);
    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);

    stop.resolve('accepted');
    retryStop.resolve('accepted');
    secondStop.resolve('accepted');
    secondRetryStop.resolve('accepted');
    await flush();

    rig.controller.pttOn();
    await flush();

    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.isAudioOpen()).toBe(true);
  });

  it('q. stop pending, new latch accepted, press: a second force_off is sent at once', async () => {
    const rig = createFakeRig();
    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);

    void rig.controller.forceOff();
    await flush();
    expect(rig.submitCalls).toEqual(['force_off']);

    rig.controller.transmitOn();
    await flush();
    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['force_off', 'transmit_on', 'force_off']);

    firstStop.resolve('accepted');
    await flush();
  });

  it('r. an accepted hold, then a newer fresh snapshot with intent latched: releasing still sends ptt_off', async () => {
    const rig = createFakeRig();
    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    rig.setState({ fresh: true, intent: 'latched' });
    await rig.controller.refresh();
    await rig.controller.pttOff();

    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
  });

  it('t. stop unanswered, then a fresh snapshot with nothing transmitting, then the old stop throws: the next press is a hold', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.holdForceOffWith(stop.promise);
    rig.controller.pttOn();
    await flush();

    const retryStop = deferred<Outcome>();
    rig.holdForceOffWith(retryStop.promise);
    await rig.controller.pttOff();

    rig.setState({ fresh: true, intent: null });
    await rig.controller.refresh();
    stop.reject(new Error('network'));
    retryStop.reject(new Error('network'));
    await flush();

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.isAudioOpen()).toBe(true);
  });

  it('u. stop unanswered, abandonSession(), then the old stop throws: the next press is a hold', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.holdForceOffWith(stop.promise);
    rig.controller.pttOn();
    await flush();

    const retryStop = deferred<Outcome>();
    rig.holdForceOffWith(retryStop.promise);
    await rig.controller.pttOff();

    rig.controller.abandonSession();
    stop.reject(new Error('network'));
    retryStop.reject(new Error('network'));
    await flush();

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.isAudioOpen()).toBe(true);
  });

  it('v. automatic stop in flight, then a manual forceOff(): its own command, two force_offs', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const stop = deferred<Outcome>();
    rig.holdForceOffWith(stop.promise);
    const automatic = rig.controller.forceOff({ automatic: true });
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);

    const manual = rig.controller.forceOff();
    stop.resolve('accepted');
    await Promise.all([automatic, manual]);

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
  });

  it('w. own latch, the first force_off throws, second press within the gesture arrives as transmitOn(): a second force_off, no transmit_on', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);
    rig.controller.pttOn();
    await flush();
    firstStop.reject(new Error('network'));
    await flush();

    rig.controller.transmitOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
  });

  it('x. own latch, the first force_off throws, pttOff(): a second force_off; its acceptance ends the claim, the next press is a hold', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);
    rig.controller.pttOn();
    await flush();
    firstStop.reject(new Error('network'));
    await flush();

    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);

    rig.controller.pttOn();
    await flush();

    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.isAudioOpen()).toBe(true);
  });

  it('y. the first force_off accepted, pttOff(): no second one', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    rig.controller.pttOn();
    await flush();
    await rig.controller.pttOff();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
  });

  it('z1. own latch, press and release with first stop unanswered, first accepted, fresh RX, new hold accepted, second stop resolves: audio stays open', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);
    rig.controller.pttOn();
    await flush();

    const secondStop = deferred<Outcome>();
    rig.holdForceOffWith(secondStop.promise);
    await rig.controller.pttOff();

    firstStop.resolve('accepted');
    await flush();

    rig.setState({ fresh: true, intent: null });
    await rig.controller.refresh();

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.isAudioOpen()).toBe(true);

    secondStop.resolve('accepted');
    await flush();

    expect(rig.isAudioOpen()).toBe(true);
  });

  it('z2. stop of latch A unanswered, fresh RX, latch B accepted, stop of B unanswered, A accepted, B throws: next press sends force_off', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const stopA = deferred<Outcome>();
    rig.holdForceOffWith(stopA.promise);
    void rig.controller.forceOff();
    await flush();

    rig.setState({ fresh: true, intent: null });
    await rig.controller.refresh();

    rig.controller.transmitOn();
    await flush();

    const stopB = deferred<Outcome>();
    rig.holdForceOffWith(stopB.promise);
    void rig.controller.forceOff();
    await flush();

    stopA.resolve('accepted');
    await flush();
    stopB.reject(new Error('network'));
    await flush();

    rig.controller.pttOn();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'transmit_on', 'force_off', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
  });

  it('z3. own latch, two overlapping forceOff() calls, first accepted, fresh RX, new hold accepted, forceOff() while second old stop unanswered: third force_off sent at once', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);
    void rig.controller.forceOff();
    await flush();

    const secondStop = deferred<Outcome>();
    rig.holdForceOffWith(secondStop.promise);
    void rig.controller.forceOff();
    await flush();

    firstStop.resolve('accepted');
    await flush();

    rig.setState({ fresh: true, intent: null });
    await rig.controller.refresh();

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    void rig.controller.forceOff();
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off', 'force_off']);

    secondStop.resolve('accepted');
    await flush();
  });

  it('z4. own latch, two overlapping forceOff() calls, first accepted, fresh RX, new hold accepted, forceOff({ automatic: true }) while second old stop unanswered: third force_off sent at once', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();

    const firstStop = deferred<Outcome>();
    rig.holdForceOffWith(firstStop.promise);
    void rig.controller.forceOff();
    await flush();

    const secondStop = deferred<Outcome>();
    rig.holdForceOffWith(secondStop.promise);
    void rig.controller.forceOff();
    await flush();

    firstStop.resolve('accepted');
    await flush();

    rig.setState({ fresh: true, intent: null });
    await rig.controller.refresh();

    rig.controller.pttOn();
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);

    void rig.controller.forceOff({ automatic: true });
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off', 'force_off']);

    secondStop.resolve('accepted');
    await flush();
  });
});

describe('ManagedTxController pttOn needs a fresh snapshot (MOR-7129)', () => {
  it('a stale document refuses the press: nothing sent, no microphone, one notice', async () => {
    const rig = createFakeRig();
    rig.setState({ fresh: false });
    expect(rig.controller.pttOn()).toBe(false);
    await flush();

    expect(rig.pttCalls).toEqual([]);
    expect(rig.submitCalls).toEqual([]);
    expect(rig.isAudioOpen()).toBe(false);
    expect(rig.refusals).toHaveLength(1);
    expect(rig.refusals[0]).toBeInstanceOf(LocalTxRefusal);
  });

  it('a fresh document keys as before, and a stale one refuses again after', async () => {
    const rig = createFakeRig();
    expect(rig.controller.pttOn()).toBe(true);
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.isAudioOpen()).toBe(true);
    expect(rig.refusals).toEqual([]);
    await rig.controller.pttOff();

    rig.setState({ fresh: false });
    expect(rig.controller.pttOn()).toBe(false);
    await flush();
    expect(rig.pttCalls).toEqual(['ptt_on', 'ptt_off']);
  });

  it('a station without transmit authority keeps pressing as before: the start is sent', async () => {
    const rig = createFakeRig();
    rig.setAuthorityUnavailable(true);
    rig.setState({ fresh: false });
    expect(rig.controller.pttOn()).toBe(true);
    await flush();

    expect(rig.pttCalls).toEqual(['ptt_on']);
    expect(rig.submitCalls).toEqual([]);
    expect(rig.refusals).toEqual([]);
  });

  it('an own latch is still stopped by a press while stale, never refused', async () => {
    const rig = createFakeRig();
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);

    rig.setState({ fresh: false });
    expect(rig.controller.pttOn()).toBe(true);
    await flush();

    expect(rig.submitCalls).toEqual(['transmit_on', 'force_off']);
    expect(rig.pttCalls).toEqual([]);
    expect(rig.refusals).toEqual([]);
  });
});

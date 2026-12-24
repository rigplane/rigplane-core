import { describe, expect, it } from 'vitest';
import { createManagedTxGesture } from '../../../../components-v2/wiring/managed-tx-gesture';
import {
  ManagedTxController,
  type ManagedOperation,
  type PttOperation,
} from '../managed-controller';
import type { ManagedTxState } from '../managed-state';

type Outcome = 'accepted' | 'rejected';

async function flush(steps = 20) {
  for (let i = 0; i < steps; i += 1) await Promise.resolve();
}

function createRig(submit: (operation: ManagedOperation) => Promise<Outcome>) {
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
  let stopNotices = 0;
  const submitCalls: ManagedOperation[] = [];

  const dependencies = {
    snapshot: () => state,
    refresh: async () => {},
    invalidate: () => {
      state = { ...state, fresh: false };
    },
    sendPtt: async (_operation: PttOperation): Promise<Outcome> => 'accepted',
    submit: async (operation: ManagedOperation) => {
      submitCalls.push(operation);
      const outcome = await submit(operation);
      if (outcome === 'accepted') {
        state = operation === 'transmit_on'
          ? {
            ...state, phase: 'active', intent: 'latched', radioTx: 'on',
            txRisk: 'confirmed-on', releaseRequired: true, remainingMs: 150_000,
            lastOperation: 'transmit_on',
          }
          : {
            ...state, phase: 'idle', intent: null, radioTx: 'off',
            txRisk: 'none', releaseRequired: false, remainingMs: null,
            lastOperation: null,
          };
      }
      return outcome;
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
    submitCalls,
    notices: () => stopNotices,
    setState: (patch: Partial<ManagedTxState>) => { state = { ...state, ...patch }; },
  };
}

describe('ManagedTxController failed-stop notice (MOR-6352)', () => {
  it('operator stop, submit throws: one notice', async () => {
    const rig = createRig(async () => {
      throw new Error('boom');
    });
    await rig.controller.forceOff();
    expect(rig.notices()).toBe(1);
  });

  it('operator stop, submit returns rejected: one notice', async () => {
    const rig = createRig(async () => 'rejected');
    await rig.controller.forceOff();
    expect(rig.notices()).toBe(1);
  });

  it('operator stop, submit accepted: no notice', async () => {
    const rig = createRig(async () => 'accepted');
    await rig.controller.forceOff();
    expect(rig.notices()).toBe(0);
  });

  it('operator stop on an own latch, submit rejected: one notice', async () => {
    const rig = createRig(async (operation) =>
      operation === 'transmit_on' ? 'accepted' : 'rejected',
    );
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);
    await rig.controller.forceOff();
    expect(rig.notices()).toBe(1);
  });

  it('automatic stop with an own transmission on: one notice', async () => {
    const rig = createRig(async (operation) =>
      operation === 'transmit_on' ? 'accepted' : 'rejected',
    );
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);
    expect(rig.controller.snapshot()).toMatchObject({
      phase: 'active',
      intent: 'latched',
      radioTx: 'on',
    });
    await rig.controller.forceOff({ automatic: true });
    expect(rig.notices()).toBe(1);
  });

  it('automatic stop while somebody else transmits: no notice', async () => {
    const rig = createRig(async () => 'rejected');
    rig.setState({ phase: 'active', intent: 'latched', radioTx: 'on' });
    await rig.controller.forceOff({ automatic: true });
    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.notices()).toBe(0);
  });

  it('automatic stop with no own transmission: no notice', async () => {
    const rig = createRig(async () => 'rejected');
    await rig.controller.forceOff({ automatic: true });
    expect(rig.notices()).toBe(0);
  });

  it('disposed controller shows nothing', async () => {
    const rig = createRig(async () => 'rejected');
    rig.controller.dispose();
    await rig.controller.forceOff();
    await rig.controller.forceOff({ automatic: true });
    expect(rig.submitCalls).toEqual(['force_off', 'force_off']);
    expect(rig.notices()).toBe(0);
  });

  it('after abandonSession a stop that fails gives one notice', async () => {
    const rig = createRig(async () => 'rejected');
    rig.controller.abandonSession();
    await rig.controller.forceOff();
    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.notices()).toBe(1);
  });

  it('stop in flight, abandonSession, then submit fails: one notice', async () => {
    let release!: (outcome: Outcome) => void;
    const gate = new Promise<Outcome>((resolve) => { release = resolve; });
    const rig = createRig(() => gate);
    const stop = rig.controller.forceOff();
    rig.controller.abandonSession();
    release('rejected');
    await stop;
    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.notices()).toBe(1);
  });

  it('stop in flight, dispose, then it fails: none', async () => {
    let release!: (outcome: Outcome) => void;
    const gate = new Promise<Outcome>((resolve) => { release = resolve; });
    const rig = createRig(() => gate);
    const stop = rig.controller.forceOff();
    rig.controller.dispose();
    release('rejected');
    await stop;
    expect(rig.submitCalls).toEqual(['force_off']);
    expect(rig.notices()).toBe(0);
  });

  it('after a failed stop a new press still sends its start', async () => {
    const rig = createRig(async (operation) =>
      operation === 'force_off' ? 'rejected' : 'accepted',
    );
    await rig.controller.forceOff();
    expect(rig.notices()).toBe(1);
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['force_off', 'transmit_on']);
    expect(rig.notices()).toBe(1);
  });

  function driveThroughGesture(rig: ReturnType<typeof createRig>) {
    // The page has not confirmed the latch yet, so the gesture routes the
    // tap as a press (pttOn) with a delayed release (pttOff) — the documented
    // trigger for the pttOn stop path — instead of a direct forceOff.
    let pendingRelease: (() => void) | null = null;
    const gesture = createManagedTxGesture(
      { latched: () => false, transmitAvailable: () => true },
      {
        pttOn: () => rig.controller.pttOn(),
        pttOff: () => { void rig.controller.pttOff(); },
        transmitOn: () => rig.controller.transmitOn(),
        forceOff: () => { void rig.controller.forceOff(); },
      },
      {
        schedule: (callback: () => void) => { pendingRelease = callback; return callback; },
        cancel: () => { pendingRelease = null; },
      },
    );
    return {
      gesture,
      release: () => { pendingRelease?.(); pendingRelease = null; },
    };
  }

  it('own-latch tap: the press reports, the release repeats silently, the next press reports again (MOR-6352)', async () => {
    const rig = createRig(async (operation) =>
      operation === 'transmit_on' ? 'accepted' : 'rejected',
    );
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);
    const { gesture, release } = driveThroughGesture(rig);
    try {
      gesture.down();
      await flush();
      gesture.up();
      release();
      await flush();
      expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
      expect(rig.notices()).toBe(1);

      gesture.down();
      await flush();
      expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off', 'force_off']);
      expect(rig.notices()).toBe(2);

      gesture.up();
      release();
      await flush();
      expect(rig.notices()).toBe(2);
    } finally {
      gesture.destroy();
    }
  });

  it('own-latch double tap: the second down repeats the stop silently (MOR-6352)', async () => {
    const rig = createRig(async (operation) =>
      operation === 'transmit_on' ? 'accepted' : 'rejected',
    );
    rig.controller.transmitOn();
    await flush();
    expect(rig.submitCalls).toEqual(['transmit_on']);
    const { gesture } = driveThroughGesture(rig);
    try {
      gesture.down();
      await flush();
      gesture.up();
      gesture.down();
      await flush();
      expect(rig.submitCalls).toEqual(['transmit_on', 'force_off', 'force_off']);
      expect(rig.notices()).toBe(1);
    } finally {
      gesture.destroy();
    }
  });
});

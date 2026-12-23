import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getTxAudioControl } from '$lib/runtime/adapters/tx-adapter';
import { runtime } from '$lib/runtime/frontend-runtime';
import {
  ManagedTxController, type ManagedOperation, type PttOperation,
} from '$lib/runtime/tx-controller/managed-controller';
import type { ManagedTxState } from '$lib/runtime/tx-controller/managed-state';
import { createManagedTxGesture, createPttHold } from '../managed-tx-gesture';

vi.mock('$lib/runtime/frontend-runtime', () => ({ runtime: { startTx: vi.fn(), stopTx: vi.fn() } }));
vi.mock('$lib/runtime/adapters/mod-input-tx-guard.svelte', () => ({ armModInputTxGuard: vi.fn() }));
vi.mock('$lib/runtime/adapters/mod-input-auto.svelte', () => ({
  autoSetLanModInputForTx: vi.fn(), restoreModInputAfterTx: vi.fn(),
}));

describe('PTT gesture with managed microphone preparation', () => {
  let cleanup = () => {};
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
  });
  afterEach(async () => {
    cleanup();
    cleanup = () => {};
    try { await vi.runOnlyPendingTimersAsync(); }
    finally { vi.useRealTimers(); }
  });

  function setup(latchAllowed: boolean, ...captureDelays: number[]) {
    const state: ManagedTxState = {
      phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none', fault: null, faultDetail: null,
      fresh: true, releaseRequired: false, configuredSeconds: 180, remainingMs: null,
      lastOperation: null,
    };
    const sendPtt = vi.fn(async (_operation: PttOperation) => 'accepted' as const);
    const submit = vi.fn(async (_operation: ManagedOperation) => 'accepted' as const);
    // Let a cancelled start settle late, as a browser permission request can.
    const startCapture = vi.mocked(runtime.startTx).mockImplementation(() => new Promise<null>((resolve) => {
      setTimeout(() => resolve(null), captureDelays.shift() ?? 0);
    }));
    const audio = getTxAudioControl();
    const stopLocalAudio = vi.fn(audio.stopLocalAudio);
    const controller = new ManagedTxController({
      snapshot: () => state, snapshotRevision: () => 0, refresh: async () => {}, invalidate: () => {},
      sendPtt, submit, startAudio: audio.startManagedTx, stopLocalAudio,
      setTot: async () => {}, onAudioDied: () => () => {},
    });
    const gesture = createManagedTxGesture({
      latched: () => false, transmitAvailable: () => controller.snapshot().fresh,
      latchAllowed: () => latchAllowed,
    }, {
      pttOn: () => controller.pttOn(), pttOff: (options) => { void controller.pttOff(options); },
      transmitOn: () => controller.transmitOn(), forceOff: () => { void controller.forceOff(); },
    }, {
      schedule: (callback, ms) => setTimeout(callback, ms),
      cancel: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
    });
    const hold = createPttHold({ press: gesture.down, release: gesture.up, abort: gesture.abort });
    cleanup = () => { hold.destroy(); gesture.destroy(); controller.dispose(); };
    return { gesture, sendPtt, submit, startCapture, stopLocalAudio };
  }

  it('stops the mic at release and drops readiness 60 ms later', async () => {
    const { gesture, sendPtt, submit, stopLocalAudio } = setup(true, 80);
    gesture.down();
    await vi.advanceTimersByTimeAsync(20);
    gesture.up();
    const stopsAtRelease = stopLocalAudio.mock.calls.slice();

    await vi.advanceTimersByTimeAsync(60);
    expect(sendPtt).not.toHaveBeenCalled();
    expect(stopsAtRelease).toEqual([[{ automatic: false }]]);
    await vi.advanceTimersByTimeAsync(240);
    expect(sendPtt).not.toHaveBeenCalled();
    expect(submit).not.toHaveBeenCalled();
    expect(stopLocalAudio).toHaveBeenCalledOnce();
  });

  it('sends at mic readiness during the hold and releases 300 ms after lift', async () => {
    const { gesture, sendPtt, stopLocalAudio } = setup(true, 60);
    // Release must keep the double-tap window even before ON is acknowledged.
    sendPtt.mockImplementationOnce(() => new Promise<'accepted'>(() => {}));
    gesture.down();
    await vi.advanceTimersByTimeAsync(59);
    expect(sendPtt).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(sendPtt.mock.calls).toEqual([['ptt_on']]);

    gesture.up();
    await vi.advanceTimersByTimeAsync(299);
    expect(sendPtt.mock.calls).toEqual([['ptt_on']]);
    expect(stopLocalAudio).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(sendPtt.mock.calls).toEqual([['ptt_on'], ['ptt_off']]);
    expect(stopLocalAudio.mock.calls).toEqual([[{ automatic: false }]]);
  });

  it('keys only the second hold after the double-tap window while the first mic start is pending', async () => {
    const { gesture, sendPtt, submit, startCapture } = setup(true, 400, 40);
    gesture.down();
    await vi.advanceTimersByTimeAsync(20);
    gesture.up();
    await vi.advanceTimersByTimeAsync(301);
    expect(sendPtt).not.toHaveBeenCalled();

    gesture.down();
    expect(startCapture).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(39);
    expect(sendPtt).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(sendPtt.mock.calls).toEqual([['ptt_on']]);

    await vi.advanceTimersByTimeAsync(39); // The first mic start settles at 400 ms.
    expect(sendPtt.mock.calls).toEqual([['ptt_on']]);
    expect(submit).not.toHaveBeenCalled();
    expect(runtime.stopTx).toHaveBeenCalledTimes(1);
  });

  it('starts a fresh mic attempt on the second tap and sends only transmit_on', async () => {
    const { gesture, sendPtt, submit, startCapture } = setup(true, 80, 100);
    gesture.down();
    await vi.advanceTimersByTimeAsync(20);
    gesture.up();
    await vi.advanceTimersByTimeAsync(30);
    gesture.down();
    gesture.up();

    await vi.advanceTimersByTimeAsync(30); // The first mic attempt settles at 80 ms.
    expect(sendPtt).not.toHaveBeenCalled();
    expect(submit).not.toHaveBeenCalled();
    expect(startCapture).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(70); // The second attempt settles at 150 ms.
    expect(submit.mock.calls).toEqual([['transmit_on']]);
    await vi.advanceTimersByTimeAsync(300);
    expect(submit.mock.calls).toEqual([['transmit_on']]);
    expect(sendPtt).not.toHaveBeenCalled();
  });

  it('aborts a held press immediately as automatic cleanup', async () => {
    const { gesture, sendPtt, submit, stopLocalAudio } = setup(true, 60);
    gesture.down();
    gesture.abort();
    expect(stopLocalAudio.mock.calls).toEqual([[{ automatic: true }]]);
    await vi.advanceTimersByTimeAsync(360);
    expect(sendPtt).not.toHaveBeenCalled();
    expect(submit).not.toHaveBeenCalled();
  });

  it('ends a sent press immediately on page loss during the double-tap window', async () => {
    const { gesture, sendPtt, stopLocalAudio } = setup(true, 60);
    gesture.down();
    await vi.advanceTimersByTimeAsync(60);
    gesture.up();
    expect(sendPtt.mock.calls).toEqual([['ptt_on']]);

    window.dispatchEvent(new Event('blur'));
    expect(sendPtt.mock.calls).toEqual([['ptt_on'], ['ptt_off']]);
    expect(stopLocalAudio.mock.calls).toEqual([[{ automatic: true }]]);
    await vi.advanceTimersByTimeAsync(300);
    expect(sendPtt.mock.calls).toEqual([['ptt_on'], ['ptt_off']]);
  });

  it('keeps momentary release immediate with no double-tap latch', async () => {
    const { gesture, sendPtt, submit, stopLocalAudio } = setup(false, 60, 10);
    gesture.down();
    gesture.up();
    expect(stopLocalAudio.mock.calls).toEqual([[{ automatic: false }]]);
    await vi.advanceTimersByTimeAsync(60);
    expect(sendPtt).not.toHaveBeenCalled();

    gesture.down();
    await vi.advanceTimersByTimeAsync(10);
    expect(sendPtt.mock.calls).toEqual([['ptt_on']]);
    gesture.up();
    expect(sendPtt.mock.calls).toEqual([['ptt_on'], ['ptt_off']]);
    await vi.advanceTimersByTimeAsync(300);
    expect(submit).not.toHaveBeenCalled();
    expect(sendPtt.mock.calls).toEqual([['ptt_on'], ['ptt_off']]);
  });
});

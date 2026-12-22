/**
 * MOR-1425 — unit tests for the rapid tuning-step accumulator in isolation
 * from the store/transport wiring (see `panel-commands.intent.isolated.test.ts`
 * for the end-to-end wiring coverage through `makeVfoHandlers()`).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  createTuningAccumulator,
  getSharedTuningAccumulator,
  getTuningBurstTargetHz,
  resetSharedTuningAccumulatorForTests,
  type TuningAccumulator,
} from '../tuning-accumulator';

describe('MOR-1425 tuning accumulator', () => {
  let emit: ReturnType<typeof vi.fn<(receiver: number, freq: number) => { status: string }>>;
  let acc: TuningAccumulator;

  beforeEach(() => {
    vi.useFakeTimers();
    emit = vi.fn((_receiver: number, _freq: number) => ({ status: 'pending' }));
    acc = createTuningAccumulator({
      emit, paceMs: 60, quietWindowMs: 4_000,
      acceptedTarget: ({ frequency }) => emit.mock.calls.some(([, target]) => target === frequency),
    });
  });

  it('coalesces absolute drag targets on the existing pace and publishes every move', () => {
    acc.jump(0, 14_040_000, 14_050_000, 1, true);
    expect(emit).toHaveBeenCalledExactlyOnceWith(0, 14_040_000);
    acc.jump(0, 14_030_000, 14_050_000, 1, true);
    expect(getTuningBurstTargetHz(0)).toBe(14_030_000);
    acc.jump(0, 14_020_000, 14_040_000, 2, true);
    expect(getTuningBurstTargetHz(0)).toBe(14_020_000);
    expect(emit).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(60);
    expect(emit.mock.calls).toEqual([[0, 14_040_000], [0, 14_020_000]]);
    acc.jump(0, 14_019_000, 14_040_000, 2, true);
    acc.jump(0, 14_019_000, 14_040_000, 2);
    vi.advanceTimersByTime(60);
    expect(emit.mock.calls.at(-1)).toEqual([0, 14_019_000]);
    expect(emit).toHaveBeenCalledTimes(3);
    expect(getTuningBurstTargetHz(0)).toBe(14_019_000);
  });

  it('certifies own drag observations without consuming markers and fences context and epoch', () => {
    let epoch = 1;
    let context = 'MAIN:A';
    const drag = createTuningAccumulator({ emit, epoch: () => epoch, context: () => context,
      acceptedTarget: ({ frequency }) => emit.mock.calls.some(([, hz]) => hz === frequency) });
    drag.jump(0, 14_040_000, 14_050_000, 1, true);
    drag.jump(0, 14_030_000, 14_050_000, 1, true);
    expect(drag.acceptsObservation(0, 14_040_000, 2)).toBe(true);
    expect(drag.acceptsObservation(0, 14_040_000, 2)).toBe(true);
    expect(drag.acceptsObservation(0, 7_050_000, 2)).toBe(false);
    expect(drag.acceptsObservation(1, 14_040_000, 2)).toBe(false);
    expect(drag.acceptsObservation(0, 14_040_000, 0)).toBe(false);
    drag.jump(0, 14_020_000, 14_040_000, 2, true);
    expect(emit).toHaveBeenCalledTimes(1);
    expect(getTuningBurstTargetHz(0)).toBe(14_020_000);
    context = 'MAIN:B';
    expect(drag.acceptsObservation(0, 14_040_000, 2)).toBe(false);
    context = 'MAIN:A'; epoch++;
    expect(drag.acceptsObservation(0, 14_040_000, 2)).toBe(false);
    drag.cancel();
  });

  it('MOR-6039: a held drag claims only what it sent, until the context changes or it is cancelled', () => {
    let context = 'MAIN:A';
    const drag = createTuningAccumulator({ emit, context: () => context });
    drag.hold(0);
    drag.jump(0, 14_040_000, 14_050_000, 1, true);
    drag.jump(0, 14_030_000, 14_050_000, 1, true); // paced, not sent yet
    expect(drag.acceptsObservation(0, 14_040_000, 2)).toBe(true);
    expect(drag.acceptsObservation(0, 14_030_000, 2)).toBe(false);
    vi.advanceTimersByTime(5_000);
    expect(drag.acceptsObservation(0, 14_040_000, 2)).toBe(true);
    expect(drag.acceptsObservation(1, 14_040_000, 2)).toBe(false);
    context = 'MAIN:B';
    expect(drag.acceptsObservation(0, 14_040_000, 2)).toBe(false);
    context = 'MAIN:A';
    drag.cancel(0);
    expect(drag.acceptsObservation(0, 14_040_000, 2)).toBe(false);
  });

  it('(f) emits an isolated single step immediately, unpaced', () => {
    acc.step(0, 14_074_000, 14_075_000, 1);
    expect(emit).toHaveBeenCalledExactlyOnceWith(0, 14_075_000);
  });

  it('(a) N rapid steps within one round trip accumulate onto the pending target, and the last frame carries confirmed + N*step', () => {
    const confirmed = 14_074_000;
    const step = 1_000;
    const N = 20;
    for (let i = 1; i <= N; i++) {
      // Each gesture computes target = displayed (still-stale confirmed) +
      // step — exactly the operator-captured mechanism from MOR-1425.
      acc.step(0, confirmed, confirmed + step, 1);
    }
    // First (cold) step emitted immediately; the rest are paced.
    expect(emit).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(60);
    const lastCall = emit.mock.calls.at(-1)!;
    expect(lastCall).toEqual([0, confirmed + N * step]);
  });

  it('(b) paced emissions during a sustained burst are at least ~60ms apart', () => {
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1); // cold, immediate
    expect(emit).toHaveBeenCalledTimes(1);

    acc.step(0, confirmed, confirmed + 2_000, 1); // hot, schedules a flush
    expect(emit).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(59);
    expect(emit).toHaveBeenCalledTimes(1); // not yet — under the pace window
    vi.advanceTimersByTime(1);
    expect(emit).toHaveBeenCalledTimes(2); // paced flush fires at >=60ms

    acc.step(0, confirmed, confirmed + 3_000, 1); // hot again, schedules another
    vi.advanceTimersByTime(59);
    expect(emit).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(1);
    expect(emit).toHaveBeenCalledTimes(3);
  });

  it('(c) a contradictory confirmed observation resets accumulation — the next step bases on the new truth', () => {
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1); // cold, immediate: target 14_075_000
    acc.step(0, confirmed, confirmed + 2_000, 1); // hot: target 14_076_000, paced

    // The operator turned the physical knob: a confirmed freq that matches
    // neither our frozen baseline (14_074_000) nor our pending target
    // (14_076_000).
    const physical = 14_200_000;
    acc.step(0, physical, physical + 1_000, 2);

    // The reset step is itself a cold start: immediate, unpaced, and its
    // delta is measured from the NEW physical truth, not the old baseline.
    expect(emit).toHaveBeenLastCalledWith(0, physical + 1_000);
  });

  it('(c) a confirmed observation that matches our own predicted target is NOT a contradiction', () => {
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1); // cold, immediate: target 14_075_000
    // Our own first write lands mid-burst — confirmed truth now equals what
    // we predicted. This must rebase, not reset: the next step's delta is
    // measured from the new (matching) baseline and continues accumulating.
    acc.step(0, confirmed + 1_000, confirmed + 1_000 + 1_000, 2);
    vi.advanceTimersByTime(60);
    expect(emit).toHaveBeenLastCalledWith(0, confirmed + 2_000);
  });

  it('(d) the accumulator expires after the quiet window and the next step is a fresh cold start', () => {
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1);
    expect(emit).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(4_001); // past quietWindowMs with no further activity

    acc.step(0, confirmed, confirmed + 1_000, 1);
    // A fresh cold start emits immediately again — no pacing delay, and
    // the target is not double-accumulated from the expired burst.
    expect(emit).toHaveBeenCalledTimes(2);
    expect(emit).toHaveBeenLastCalledWith(0, confirmed + 1_000);
  });

  it('(e) expires when the retained lifecycle OBJECT mutates to a terminal status after emit — the real dispatchRadioIntent shape (review B3)', () => {
    // `dispatchRadioIntent` returns a `CommandLifecycle` object that starts
    // 'pending' and is MUTATED IN PLACE later, once the transport resolves
    // it — never replaced with a fresh object carrying the final status.
    // A mock that returns `{status:'failed'}` straight away (the pre-fix
    // test) exercises a shape production never produces.
    const lifecycle = { status: 'pending' };
    emit.mockReturnValueOnce(lifecycle);
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1); // cold, immediate — still pending

    // The async failure arrives later by mutating the SAME retained object,
    // exactly like `failCommand`/`acknowledgeCommand` do in production.
    lifecycle.status = 'failed';

    acc.step(0, confirmed, confirmed + 2_000, 1);
    // Treated as a fresh cold start (the prior burst is dead), not an
    // accumulation onto a target that will never be retried. If the
    // accumulator had snapshotted `.status` at emit time instead of
    // retaining the object, this step would see the STALE 'pending' value
    // and wrongly accumulate (paced, not immediate) instead.
    expect(emit).toHaveBeenCalledTimes(2);
    expect(emit).toHaveBeenLastCalledWith(0, confirmed + 2_000);
  });

  it('tracks receivers independently', () => {
    acc.step(0, 14_074_000, 14_075_000, 1);
    acc.step(1, 7_100_000, 7_101_000, 1);
    expect(emit).toHaveBeenNthCalledWith(1, 0, 14_075_000);
    expect(emit).toHaveBeenNthCalledWith(2, 1, 7_101_000);
  });

  it('(g) jump(receiver, freq) clears accumulator state and emits the exact frequency immediately, unpaced — even mid-burst (review B1)', () => {
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1); // cold, immediate
    acc.step(0, confirmed, confirmed + 1_000, 1); // hot, accumulates, paced flush pending
    expect(emit).toHaveBeenCalledTimes(1);

    acc.jump(0, 18_100_000); // absolute target — must land EXACTLY, not accumulate
    expect(emit).toHaveBeenCalledTimes(2);
    expect(emit).toHaveBeenLastCalledWith(0, 18_100_000);

    // The pending paced flush from the pre-jump burst must not fire
    // afterward and corrupt the jump target.
    vi.advanceTimersByTime(60);
    expect(emit).toHaveBeenCalledTimes(2);

    // The next step is a fresh cold start off the jumped-to frequency, not
    // a continuation of the pre-jump burst.
    acc.step(0, 18_100_000, 18_101_000, 1);
    expect(emit).toHaveBeenCalledTimes(3);
    expect(emit).toHaveBeenLastCalledWith(0, 18_101_000);
  });

  it('an anchored jump retains its target for a relative step before echo', () => {
    acc.jump(0, 7_128_000, 7_047_500, 1);
    vi.advanceTimersByTime(500); // Display-only hold may expire before readback.
    acc.step(0, 7_047_500, 7_048_500, 1);
    vi.advanceTimersByTime(60);
    expect(emit.mock.calls).toEqual([[0, 7_128_000], [0, 7_129_000]]);
  });

  it.each(['failure', 'epoch', 'generation', 'context', 'quiet'] as const)(
    'an anchored jump stops accumulating after %s invalidation', (invalidation) => {
      let epoch = 1;
      let generation = 1;
      let context = 'A';
      const lifecycle = { status: 'pending' };
      const send = vi.fn(() => lifecycle);
      const guarded = createTuningAccumulator({
        emit: send, epoch: () => epoch, generation: () => generation,
        context: () => context,
      });
      guarded.jump(0, 7_128_000, 7_047_500, 1);
      if (invalidation === 'failure') lifecycle.status = 'failed';
      if (invalidation === 'epoch') epoch++;
      if (invalidation === 'generation') generation++;
      if (invalidation === 'context') context = 'B';
      if (invalidation === 'quiet') vi.advanceTimersByTime(4_000);
      guarded.step(0, 7_047_500, 7_048_500, 1);
      expect(send.mock.calls).toEqual([[0, 7_128_000], [0, 7_048_500]]);
      guarded.cancel();
    },
  );

  it('(h) an intermediate own-write echo mid-burst rebases without reset — accumulation survives and emitted targets never go backward (review B2)', () => {
    const confirmed = 14_074_000;
    const step = 1_000;

    acc.step(0, confirmed, confirmed + step, 1); // cold, immediate: target C+1_000
    acc.step(0, confirmed, confirmed + step, 1); // hot: target C+2_000, paced
    acc.step(0, confirmed, confirmed + step, 1); // hot: target C+3_000, same paced flush
    vi.advanceTimersByTime(60); // flush carries the latest target: C+3_000

    acc.step(0, confirmed, confirmed + step, 1); // hot, still no echo yet: target C+4_000, paced
    vi.advanceTimersByTime(60); // flush: C+4_000 already sent to the radio

    // The echo of the VERY FIRST write (C+1_000 — long superseded by the
    // C+4_000 already in flight) finally lands: an INTERMEDIATE target, not
    // the frozen baseline (C) and not the current pending target either —
    // exactly the failure mode from the live capture (review B2).
    acc.step(0, confirmed + step, confirmed + 2 * step, 2);
    vi.advanceTimersByTime(60);

    const targets = emit.mock.calls.map(([, freq]) => freq);
    expect(targets).toEqual([
      confirmed + step,
      confirmed + 3 * step,
      confirmed + 4 * step,
      confirmed + 5 * step,
    ]);
    for (let i = 1; i < targets.length; i++) {
      expect(targets[i]).toBeGreaterThanOrEqual(targets[i - 1]);
    }
  });

  it('(i) resets accumulation when the control-session epoch changes mid-burst (review B4)', () => {
    let epoch = 1;
    const local = createTuningAccumulator({ emit, paceMs: 60, quietWindowMs: 4_000, epoch: () => epoch });
    const confirmed = 14_074_000;
    local.step(0, confirmed, confirmed + 1_000, 1); // cold, immediate
    local.step(0, confirmed, confirmed + 1_000, 1); // hot, paced

    epoch = 2; // reconnect — a NEW control session
    local.step(0, confirmed, confirmed + 1_000, 1);

    // Treated as a fresh cold start under the new epoch, not a continuation
    // of the pre-reconnect accumulation.
    expect(emit).toHaveBeenCalledTimes(2);
    expect(emit).toHaveBeenLastCalledWith(0, confirmed + 1_000);
  });

  it('(j) resets accumulation when the capabilities generation changes mid-burst (review B4)', () => {
    let generation: number | null = 7;
    const local = createTuningAccumulator({ emit, paceMs: 60, quietWindowMs: 4_000, generation: () => generation });
    const confirmed = 14_074_000;
    local.step(0, confirmed, confirmed + 1_000, 1); // cold, immediate
    local.step(0, confirmed, confirmed + 1_000, 1); // hot, paced

    generation = 8; // radio switch / re-negotiated capabilities
    local.step(0, confirmed, confirmed + 1_000, 1);

    expect(emit).toHaveBeenCalledTimes(2);
    expect(emit).toHaveBeenLastCalledWith(0, confirmed + 1_000);
  });

  it('MOR-1864 fails closed on missing, regressed, or contradictory marker evidence', () => {
    for (const [marker, frequency] of [[null, 14_074_000], [0, 14_074_000], [1, 14_080_000]] as const) {
      emit.mockClear();
      const local = createTuningAccumulator({ emit, paceMs: 60 });
      local.step(0, 14_074_000, 14_075_000, 1);
      local.step(0, frequency, frequency + 1_000, marker);
      expect(emit).toHaveBeenCalledTimes(2);
      expect(emit).toHaveBeenLastCalledWith(0, frequency + 1_000);
    }
  });

  it('MOR-1864/MOR-4393 preserves a repolled equal value; a denied changed value is foreign', () => {
    const acceptedTarget = vi.fn(() => false);
    const local = createTuningAccumulator({ emit, paceMs: 60, acceptedTarget });
    local.step(0, 14_074_000, 14_075_000, 1);
    local.step(0, 14_074_000, 14_075_000, 2); // newer field marker, same value
    vi.advanceTimersByTime(60);
    expect(emit).toHaveBeenLastCalledWith(0, 14_076_000);
    expect(acceptedTarget).not.toHaveBeenCalled();

    // A changed value still queries the single lifecycle-backed association;
    // it matches nothing there, so the value is foreign even though it
    // equals this burst's own first send — cold reset with an immediate
    // re-emit, never a paced continuation. (The MOR-4393 send ledger that
    // used to claim this echo is gone: one association mechanism.)
    const calls = emit.mock.calls.length;
    local.step(0, 14_075_000, 14_076_000, 3);
    expect(emit).toHaveBeenCalledTimes(calls + 1);
    expect(emit).toHaveBeenLastCalledWith(0, 14_076_000);
    expect(acceptedTarget).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      frequency: 14_075_000, observationMarker: 3,
    }));
  });

  it.each([14_074_500, 14_200_000])(
    'MOR-1864 treats unmatched physical value %i as cold regardless of numeric segment',
    (physical) => {
      const local = createTuningAccumulator({ emit, paceMs: 60, acceptedTarget: () => false });
      local.step(0, 14_074_000, 14_076_000, 1);
      local.step(0, physical, physical + 1_000, 2);
      expect(emit).toHaveBeenCalledTimes(2);
      expect(emit).toHaveBeenLastCalledWith(0, physical + 1_000);
    },
  );

  it('MOR-1864 rechecks selected identity and terminal/quiet fences at paced flush', () => {
    let context = 'ab:main:A';
    const lifecycle = { status: 'pending' };
    emit.mockReturnValue(lifecycle);
    const local = createTuningAccumulator({
      emit, paceMs: 60, quietWindowMs: 4_000, context: () => context,
    });
    local.step(0, 14_074_000, 14_075_000, 1);
    local.step(0, 14_074_000, 14_075_000, 1);
    context = 'ab:main:B';
    vi.advanceTimersByTime(60);
    expect(emit).toHaveBeenCalledTimes(1);

    context = 'ab:main:A';
    local.step(0, 14_074_000, 14_075_000, 2);
    local.step(0, 14_074_000, 14_075_000, 2);
    lifecycle.status = 'failed';
    vi.advanceTimersByTime(60);
    expect(emit).toHaveBeenCalledTimes(2);
  });
});

describe('MOR-2464 display-only tuning-burst publication', () => {
  let emit: ReturnType<typeof vi.fn<(receiver: number, freq: number) => { status: string }>>;

  beforeEach(() => {
    vi.useFakeTimers();
    resetSharedTuningAccumulatorForTests();
    emit = vi.fn((_receiver: number, _freq: number) => ({ status: 'pending' }));
  });
  afterEach(() => {
    resetSharedTuningAccumulatorForTests();
    vi.useRealTimers();
  });

  it('publishes the accumulated target including paced-unsent steps, ahead of the last emit', () => {
    const acc = createTuningAccumulator({ emit, paceMs: 60, quietWindowMs: 4_000 });
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1); // cold: emit C+1k
    acc.step(0, confirmed, confirmed + 1_000, 1); // hot: same stale confirmed, delta +1k, unsent
    expect(emit).toHaveBeenCalledTimes(1);
    expect(getTuningBurstTargetHz(0)).toBe(confirmed + 2_000);
  });

  it('expires the visual hold after the input quiet while accumulation authority survives', () => {
    const acc = createTuningAccumulator({
      emit, paceMs: 60, quietWindowMs: 4_000, visualHoldMs: 200,
    });
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1);
    expect(getTuningBurstTargetHz(0)).toBe(confirmed + 1_000);
    vi.advanceTimersByTime(201);
    expect(getTuningBurstTargetHz(0)).toBeNull();
    // 201ms in, the 4s accumulation window is still hot: the next step
    // paces (no immediate emit) and keeps accumulating — the visual hold
    // and the accumulation quiet window are separate authorities.
    acc.step(0, confirmed, confirmed + 1_000, 1);
    expect(emit).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(60);
    expect(emit).toHaveBeenLastCalledWith(0, confirmed + 2_000);
  });

  it('extends the hold on every accepted step, including an unchanged-command repeat', () => {
    const acc = createTuningAccumulator({
      emit, paceMs: 60, quietWindowMs: 4_000, visualHoldMs: 200,
      // The mock stands in for the lifecycle-backed association, which
      // matches this burst's own still-pending send.
      acceptedTarget: ({ frequency }) => emit.mock.calls.some(([, target]) => target === frequency),
    });
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1);
    vi.advanceTimersByTime(150);
    // The echo confirms the first write. MOR-4393: the echo of our own
    // still-pending send continues the burst through the single
    // lifecycle-backed association instead of cold-starting it, so the
    // unchanged target waits for the pace rather than re-emitting
    // immediately. It is still local input: the visual latch refreshes.
    acc.step(0, confirmed + 1_000, confirmed + 1_000, 2);
    expect(emit).toHaveBeenCalledTimes(1);
    expect(emit).toHaveBeenLastCalledWith(0, confirmed + 1_000);
    vi.advanceTimersByTime(100); // 250ms past the FIRST input, 100ms past the second
    expect(getTuningBurstTargetHz(0)).toBe(confirmed + 1_000);
    vi.advanceTimersByTime(101);
    expect(getTuningBurstTargetHz(0)).toBeNull();
  });

  it('tracks a mid-burst direction reversal in the published target', () => {
    const acc = createTuningAccumulator({ emit, paceMs: 60, quietWindowMs: 4_000 });
    const confirmed = 14_074_000;
    acc.step(0, confirmed, confirmed + 1_000, 1);
    acc.step(0, confirmed, confirmed + 1_000, 1);
    // The displayed frequency is still the stale confirmed value; one press
    // of the opposite arrow requests confirmed - step: delta -1k, hot.
    acc.step(0, confirmed, confirmed - 1_000, 1);
    expect(emit).toHaveBeenCalledTimes(1);
    expect(getTuningBurstTargetHz(0)).toBe(confirmed + 1_000);
  });

  it('publishes a jump target and retires any prior burst publication', () => {
    const acc = createTuningAccumulator({ emit, paceMs: 60, quietWindowMs: 4_000 });
    acc.step(0, 14_074_000, 14_075_000, 1);
    acc.jump(0, 18_100_000);
    expect(getTuningBurstTargetHz(0)).toBe(18_100_000);
    vi.advanceTimersByTime(60); // the pre-jump paced flush never resurrects it
    expect(getTuningBurstTargetHz(0)).toBe(18_100_000);
  });

  it('releases immediately when the burst lifecycle resolves terminally', () => {
    const lifecycle = { status: 'pending' };
    emit.mockReturnValueOnce(lifecycle);
    const acc = createTuningAccumulator({
      emit, paceMs: 60, quietWindowMs: 4_000, visualHoldMs: 200,
    });
    acc.step(0, 14_074_000, 14_075_000, 1);
    expect(getTuningBurstTargetHz(0)).toBe(14_075_000);
    lifecycle.status = 'failed';
    expect(getTuningBurstTargetHz(0)).toBeNull();
  });

  it('cancel(receiver) retires the publication for that receiver only', () => {
    const acc = createTuningAccumulator({ emit, paceMs: 60, quietWindowMs: 4_000 });
    acc.step(0, 14_074_000, 14_075_000, 1);
    acc.step(1, 7_100_000, 7_101_000, 1);
    acc.cancel(0);
    expect(getTuningBurstTargetHz(0)).toBeNull();
    expect(getTuningBurstTargetHz(1)).toBe(7_101_000);
  });

  it.each([
    ['session epoch', (mutate: { epoch: () => number }) => { mutate.epoch = () => 2; }],
    ['provider generation', (mutate: { generation: () => number | null }) => { mutate.generation = () => 8; }],
    ['selected VFO context', (mutate: { context: () => string | null }) => { mutate.context = () => 'ab:main:B'; }],
  ] as const)('releases on a mid-hold %s reset', (_label, reset) => {
    const mutable = { epoch: () => 1, generation: () => 7 as number | null, context: () => 'ab:main:A' as string | null };
    const acc = createTuningAccumulator({
      emit, paceMs: 60, quietWindowMs: 4_000, visualHoldMs: 200,
      epoch: () => mutable.epoch(), generation: () => mutable.generation(), context: () => mutable.context(),
    });
    acc.step(0, 14_074_000, 14_075_000, 1);
    expect(getTuningBurstTargetHz(0)).toBe(14_075_000);
    reset(mutable);
    expect(getTuningBurstTargetHz(0)).toBeNull();
  });

  it('cancel() with no receiver retires markerless publications too (jump and cold step without pending entries)', () => {
    const acc = createTuningAccumulator({ emit, paceMs: 60, quietWindowMs: 4_000 });
    // A jump publishes without creating a pending entry; so does a cold
    // step with no valid observation marker.
    acc.jump(0, 18_100_000);
    acc.step(1, 7_100_000, 7_101_000, null);
    expect(getTuningBurstTargetHz(0)).toBe(18_100_000);
    expect(getTuningBurstTargetHz(1)).toBe(7_101_000);
    acc.cancel();
    expect(getTuningBurstTargetHz(0)).toBeNull();
    expect(getTuningBurstTargetHz(1)).toBeNull();
  });

  it('re-binds the publication to the paced flush lifecycle so a fresh terminal failure invalidates it immediately', () => {
    const acc = createTuningAccumulator({ emit, paceMs: 60, quietWindowMs: 4_000, visualHoldMs: 200 });
    const confirmed = 14_074_000;
    const cold = { status: 'pending' };
    emit.mockReturnValueOnce(cold);
    acc.step(0, confirmed, confirmed + 1_000, 1); // cold emit carries `cold`
    const hot = { status: 'pending' };
    emit.mockReturnValueOnce(hot);
    acc.step(0, confirmed, confirmed + 1_000, 1); // hot; the paced flush will emit `hot`
    vi.advanceTimersByTime(60); // flush emits — the publication must now track `hot`
    expect(emit).toHaveBeenCalledTimes(2);
    hot.status = 'failed';
    // Still inside the visual hold, and `cold` never went terminal — the
    // FRESH emit's failure must still kill the displayed target.
    expect(getTuningBurstTargetHz(0)).toBeNull();
    // And the flush did not extend the hold past the last input.
    vi.advanceTimersByTime(141); // 201ms past the input, 141ms past the flush
    expect(getTuningBurstTargetHz(0)).toBeNull();
  });

  it('measures visual staleness on the accumulator clock, not Date.now', () => {
    let clock = 1_000;
    const acc = createTuningAccumulator({
      emit, paceMs: 60, quietWindowMs: 4_000, visualHoldMs: 200, now: () => clock,
    });
    acc.step(0, 14_074_000, 14_075_000, 1);
    vi.advanceTimersByTime(100); // timer/Date clock: only 100ms elapsed
    clock += 250; // the injected clock says the input is already 250ms old
    expect(getTuningBurstTargetHz(0)).toBeNull();
  });
});

describe('MOR-4393 step tuning under CI-V readback latency', () => {
  let emit: ReturnType<typeof vi.fn<(receiver: number, freq: number) => { status: string }>>;

  beforeEach(() => {
    vi.useFakeTimers();
    emit = vi.fn((_receiver: number, _freq: number) => ({ status: 'pending' }));
  });

  function slowLinkAccumulator() {
    // The mock stands in for the extended lifecycle-backed association,
    // which matches an exact in-burst target while its send is still pending
    // or once acknowledged — never for a value this burst did not send.
    return createTuningAccumulator({
      emit, paceMs: 60, quietWindowMs: 4_000,
      acceptedTarget: ({ frequency }) => emit.mock.calls.some(([, target]) => target === frequency),
    });
  }

  it('12 presses with the readback lagging past the pace window land at base + 12 steps', () => {
    const acc = slowLinkAccumulator();
    const base = 14_250_000;
    const step = 1_000;
    acc.step(0, base, base + step, 1); // press 1: cold, immediate emit base+1k
    for (let i = 0; i < 4; i++) acc.step(0, base, base + step, 1); // presses 2-5, stale readback
    vi.advanceTimersByTime(60); // paced flush carries base+5k
    expect(emit.mock.calls.at(-1)).toEqual([0, base + 5 * step]);
    // The echo of send #1 lands mid-burst while nothing is acknowledged yet:
    acc.step(0, base + step, base + 2 * step, 2); // press 6
    expect(emit).toHaveBeenCalledTimes(2); // hot continuation — no cold re-emit
    for (let i = 0; i < 3; i++) acc.step(0, base + step, base + 2 * step, 2); // presses 7-9
    // A late echo of the superseded base+5k flush must not pull the target back:
    acc.step(0, base + 5 * step, base + 6 * step, 3); // press 10
    for (let i = 0; i < 2; i++) acc.step(0, base + 5 * step, base + 6 * step, 3); // presses 11-12
    vi.advanceTimersByTime(60);
    const targets = emit.mock.calls.map(([, freq]) => freq);
    for (let i = 1; i < targets.length; i++) expect(targets[i]).toBeGreaterThanOrEqual(targets[i - 1]!);
    expect(targets.at(-1)).toBe(base + 12 * step);
  });

  it('attributes an unacknowledged own-send echo to the burst, but not a foreign value', () => {
    const acc = slowLinkAccumulator();
    acc.step(0, 14_250_000, 14_251_000, 1);
    vi.advanceTimersByTime(60);
    expect(acc.acceptsObservation(0, 14_251_000, 2)).toBe(true);
    expect(acc.acceptsObservation(0, 14_900_000, 2)).toBe(false);
  });

  it('adopts a genuine external change after the last send and steps from it', () => {
    const acc = slowLinkAccumulator();
    const base = 14_250_000;
    acc.step(0, base, base + 1_000, 1);
    vi.advanceTimersByTime(60);
    // The front panel moves the VFO somewhere this burst never sent:
    acc.step(0, 14_900_000, 14_901_000, 2);
    expect(emit).toHaveBeenLastCalledWith(0, 14_901_000);
    expect(emit).toHaveBeenCalledTimes(2); // lone cold sends once; cold adopt, one immediate emit
    acc.step(0, 14_900_000, 14_901_000, 2); // next press steps from the new truth
    vi.advanceTimersByTime(60);
    expect(emit).toHaveBeenLastCalledWith(0, 14_902_000);
  });

  it('reconciles once to the final readback after the burst settles', () => {
    const acc = slowLinkAccumulator();
    const base = 14_250_000;
    for (let i = 0; i < 12; i++) acc.step(0, base, base + 1_000, 1);
    vi.advanceTimersByTime(60);
    expect(emit.mock.calls.at(-1)).toEqual([0, base + 12_000]);
    vi.advanceTimersByTime(4_000); // burst settles — the radio readback is the truth
    acc.step(0, base + 12_000, base + 13_000, 2);
    expect(emit).toHaveBeenLastCalledWith(0, base + 13_000);
    expect(emit).toHaveBeenCalledTimes(3); // no corrective emit beyond the press
  });
});

describe('MOR-1425 getSharedTuningAccumulator (review B5)', () => {
  afterEach(() => resetSharedTuningAccumulatorForTests());

  it('returns the SAME instance across repeated calls, independent of caller options — the fix for two live accumulators per receiver', () => {
    vi.useFakeTimers();
    const sharedEmit = vi.fn((_r: number, _f: number) => ({ status: 'pending' }));
    const first = getSharedTuningAccumulator({ emit: sharedEmit, paceMs: 60, quietWindowMs: 4_000 });
    // A second "composition root" constructs its OWN options object (its
    // own emit spy) — this must not create a second, independently-tracked
    // accumulator for the same receiver.
    const second = getSharedTuningAccumulator({ emit: vi.fn(), paceMs: 60, quietWindowMs: 4_000 });
    expect(second).toBe(first);

    const confirmed = 14_074_000;
    const step = 1_000;
    first.step(0, confirmed, confirmed + step, 1); // cold, immediate
    expect(sharedEmit).toHaveBeenCalledTimes(1);

    // If `second` tracked independent state, this would ALSO be a cold,
    // immediate start (on `second`'s own emit spy). Because it shares
    // `first`'s pending burst instead, it accumulates and paces.
    second.step(0, confirmed, confirmed + step, 1);
    expect(sharedEmit).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(60);
    expect(sharedEmit).toHaveBeenCalledTimes(2);
    expect(sharedEmit).toHaveBeenLastCalledWith(0, confirmed + 2 * step);
    vi.useRealTimers();
  });
});

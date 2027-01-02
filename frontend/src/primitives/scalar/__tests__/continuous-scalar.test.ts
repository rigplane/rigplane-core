import { describe, expect, it, vi } from 'vitest';
import type { ControlFeedback } from '$lib/runtime/adapters/panel-adapters';
import {
  createBipolarContinuousScalarPolicy,
  createContinuousScalar,
  createDiscreteContinuousScalarPolicy,
  createHBarContinuousScalarPolicy,
  createKnobContinuousScalarPolicy,
  createRenderedNativeRangeContinuousScalarPolicy,
  createContinuousScalarRendererSeat,
  nativeRangeCommitOnReleaseContinuousScalarPolicy,
  nativeRangeContinuousScalarPolicy,
  type CommandScalarFeedback,
  type ContinuousScalarInput,
  type ReadingScalarInput,
  type ScalarDomain,
} from '../continuous-scalar.svelte';

const ACTUAL_CONTRACT_FITS: ControlFeedback<number> extends CommandScalarFeedback ? true : false = true;

const DOMAIN: ScalarDomain = {
  min: 0,
  max: 5_000,
  step: 100,
  defaultValue: 2_400,
  fineStepDivisor: 10,
};
const NORMALIZED_DOMAIN: ScalarDomain = {
  min: 0,
  max: 1,
  step: 0.01,
  defaultValue: null,
  fineStepDivisor: 10,
};

const feedback = (
  phase: CommandScalarFeedback['phase'] = 'idle',
  over: Partial<CommandScalarFeedback> = {},
): Readonly<CommandScalarFeedback> => ({
  confirmed: 2_400,
  target: null,
  requestedTarget: null,
  phase,
  busy: ['submitted', 'queued', 'dispatched', 'awaiting-confirmation'].includes(phase),
  availability: phase === 'unavailable' ? 'unavailable' : 'available',
  outcome: null,
  lifecycleId: null,
  transitionId: null,
  providerGeneration: 3,
  sessionEpoch: 7,
  scope: { control: 'filter-width', receiver: 0, slot: 'main' },
  repeatPolicy: 'latest-target-wins',
  ...over,
});

const commandInput = (
  request: (value: number) => void,
  over: Partial<Omit<Extract<ContinuousScalarInput, { evidence: 'command-feedback' }>, 'evidence'>> = {},
): Extract<ContinuousScalarInput, { evidence: 'command-feedback' }> => ({
  evidence: 'command-feedback',
  domain: DOMAIN,
  enabled: true,
  request,
  feedback: feedback(),
  command: 'set_filter_width',
  ...over,
});

const readingInput = (
  request: (value: number) => void,
  over: Partial<Omit<ReadingScalarInput, 'evidence'>> = {},
): ReadingScalarInput => ({
  evidence: 'reading',
  domain: DOMAIN,
  enabled: true,
  request,
  reading: { status: 'known', value: 2_400 },
  ownerKey: 'filter-width:main',
  ...over,
});

function commandSetup(
  policy = createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 50 }),
  initial?: Partial<Omit<Extract<ContinuousScalarInput, { evidence: 'command-feedback' }>, 'evidence'>>,
) {
  const request = vi.fn<(value: number) => void>();
  let current = commandInput(request, initial);
  const scalar = createContinuousScalar(() => current, policy);
  return {
    scalar,
    request,
    read: () => current,
    update: (
      over: Partial<Omit<Extract<ContinuousScalarInput, { evidence: 'command-feedback' }>, 'evidence'>>,
    ) => { current = { ...current, ...over }; },
  };
}

function readingSetup(
  policy = createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 50 }),
  initial?: Partial<Omit<ReadingScalarInput, 'evidence'>>,
) {
  const request = vi.fn<(value: number) => void>();
  let current = readingInput(request, initial);
  const scalar = createContinuousScalar(() => current, policy);
  return {
    scalar,
    request,
    read: () => current,
    update: (over: Partial<Omit<ReadingScalarInput, 'evidence'>>) => {
      current = { ...current, ...over };
    },
  };
}

describe('continuous scalar contract', () => {
  it('publishes a frozen exact domain snapshot without erasing known invalid-domain truth', () => {
    const invalidDomain: ScalarDomain = {
      min: 0,
      max: Number.NaN,
      step: 100,
      defaultValue: 2_400,
      fineStepDivisor: 10,
      keyboardStep: 50,
    };
    const { scalar, request } = readingSetup(undefined, { domain: invalidDomain });
    const view = scalar.view;

    expect(view).toMatchObject({
      canonical: 2_400,
      displayed: 2_400,
      editable: false,
      domainValid: false,
      domain: invalidDomain,
    });
    expect(view.domain).not.toBe(invalidDomain);
    expect(Object.isFrozen(view.domain)).toBe(true);
    scalar.attachRenderer().nativeInput(2_500);
    expect(request).not.toHaveBeenCalled();
  });

  it('keeps command truth and presentation while an invalid domain disables behavior', () => {
    const failed = feedback('failed', {
      target: 2_700,
      requestedTarget: 2_700,
      transitionId: 'failed-invalid-domain',
      outcome: { phase: 'failed', error: 'radio rejected' },
    });
    const { scalar } = commandSetup(undefined, {
      domain: { ...DOMAIN, step: 0 },
      feedback: failed,
    });

    expect(scalar.view).toMatchObject({
      canonical: 2_400,
      displayed: 2_400,
      domainValid: false,
      editable: false,
      phase: 'failed',
      error: 'radio rejected',
      presentation: { targetDescription: '2700', currentStatus: 'Failed: 2700' },
    });
  });

  it('keeps reading evidence honest for known, unknown, and non-finite values', () => {
    const { scalar, request, update } = readingSetup();
    const lease = scalar.attachRenderer();
    expect(scalar.view).toMatchObject({
      evidence: 'reading',
      canonical: 2_400,
      displayed: 2_400,
      confirmed: null,
      target: null,
      requested: null,
      phase: null,
      presentation: null,
      announcement: null,
      editable: true,
    });

    update({ reading: { status: 'unknown' } });
    expect(scalar.view).toMatchObject({ canonical: null, displayed: null, editable: false });
    lease.nativeInput(1_500);
    expect(request).not.toHaveBeenCalled();

    update({ reading: { status: 'known', value: Number.NaN } });
    expect(scalar.view).toMatchObject({ canonical: null, displayed: null, editable: false });
    update({ enabled: false, reading: { status: 'known', value: 2_400 } });
    lease.nativeInput(1_600);
    expect(request).not.toHaveBeenCalled();
  });

  it('preserves the full command envelope while deriving fail-closed scalar fields', () => {
    expect(ACTUAL_CONTRACT_FITS).toBe(true);
    const pending = feedback('awaiting-confirmation', {
      confirmed: 2_400,
      target: 2_800,
      requestedTarget: 2_800,
      lifecycleId: 'life-1',
      transitionId: 'transition-1',
    });
    const { scalar, update } = commandSetup(undefined, { feedback: pending });
    expect(scalar.view).toMatchObject({
      evidence: 'command-feedback',
      feedback: pending,
      canonical: 2_400,
      confirmed: 2_400,
      target: 2_800,
      requested: 2_800,
      phase: 'awaiting-confirmation',
      busy: true,
      presentation: {
        attributes: { 'aria-busy': 'true' },
        currentStatus: 'Awaiting confirmation: 2800',
      },
      announcement: 'Awaiting confirmation: 2800',
    });
    expect(scalar.view).toMatchObject({
      presentation: { currentStatus: 'Awaiting confirmation: 2800' },
      announcement: null,
    });

    const malformed = feedback('submitted', {
      confirmed: Number.POSITIVE_INFINITY,
      target: 2_900,
      requestedTarget: 2_900,
      transitionId: 'transition-2',
    });
    update({ feedback: malformed });
    const malformedView = scalar.view;
    expect(malformedView.evidence).toBe('command-feedback');
    if (malformedView.evidence === 'command-feedback') expect(malformedView.feedback).toBe(malformed);
    expect(malformedView).toMatchObject({ canonical: null, displayed: null, editable: false });
  });
});

describe('continuous scalar source policies', () => {
  it('keeps Discrete ordinary and fine wheel increments distinct from HBar', () => {
    const policy = createDiscreteContinuousScalarPolicy({ debounceMs: 0 });
    const domain = { min: 0, max: 10, step: 2, defaultValue: null, fineStepDivisor: 4 };

    expect(policy.wheel(4, { direction: 1, fine: false }, domain)).toBe(6);
    expect(policy.wheel(4, { direction: -1, fine: true }, domain)).toBe(3.5);
    expect(createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 0 })
      .wheel(4, { direction: 1, fine: false }, domain)).toBe(10);
  });

  it('ignores Discrete keyboardStep while preserving declared-step keyboard behavior', () => {
    const policy = createDiscreteContinuousScalarPolicy({ debounceMs: 0 });
    const { scalar, request } = readingSetup(policy, {
      domain: { min: 0, max: 10, step: 2, defaultValue: null, fineStepDivisor: 4, keyboardStep: Infinity },
      reading: { status: 'known', value: 4 },
    });

    expect(scalar.view.domainValid).toBe(true);
    expect('keyboardStep' in scalar.view.domain).toBe(false);
    scalar.attachRenderer().key({ key: 'ArrowRight', fine: false });
    expect(request).toHaveBeenCalledExactlyOnceWith(6);
  });

  it('keeps absent Discrete reset inert while HBar resets to min', () => {
    const domain = { min: 0, max: 10, step: 1, defaultValue: null, fineStepDivisor: 10 };
    const discrete = readingSetup(createDiscreteContinuousScalarPolicy({ debounceMs: 0 }), {
      domain, reading: { status: 'known', value: 5 },
    });
    const hbar = readingSetup(createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 0 }), {
      domain, reading: { status: 'known', value: 5 },
    });

    discrete.scalar.attachRenderer().reset();
    hbar.scalar.attachRenderer().reset();
    expect(discrete.request).not.toHaveBeenCalled();
    expect(hbar.request).toHaveBeenCalledExactlyOnceWith(0);
  });

  it('dispatches a Discrete wheel at the canonical boundary', () => {
    const policy = createDiscreteContinuousScalarPolicy({ debounceMs: 0 });
    const { scalar, request } = readingSetup(policy, {
      domain: { min: 0, max: 10, step: 1, defaultValue: null, fineStepDivisor: 10 },
      reading: { status: 'known', value: 10 },
    });

    scalar.attachRenderer().wheel({ direction: 1, fine: false });
    expect(request).toHaveBeenCalledExactlyOnceWith(10);
  });

  it('keeps Knob input anchored to confirmed value and ignores keyboardStep', () => {
    const policy = createKnobContinuousScalarPolicy({ debounceMs: 0 });
    const { scalar, request } = readingSetup(policy, {
      domain: {
        min: 0, max: 100, step: 10, defaultValue: null,
        fineStepDivisor: 10, keyboardStep: Number.POSITIVE_INFINITY,
      },
      reading: { status: 'known', value: 50 },
    });
    const lease = scalar.attachRenderer();

    expect(scalar.view).toMatchObject({ domainValid: true, displayed: 50 });
    expect('keyboardStep' in scalar.view.domain).toBe(false);
    lease.wheel({ direction: 1, fine: false });
    lease.wheel({ direction: 1, fine: false });
    lease.key({ key: 'ArrowRight', fine: false });
    lease.key({ key: 'ArrowRight', fine: false });

    expect(request.mock.calls).toEqual([[80], [80], [60], [60]]);
    expect(scalar.view).toMatchObject({ canonical: 50, displayed: 50 });
  });

  it('clears zero-idle Knob wheel state when the incoming value confirms the request', () => {
    const policy = createKnobContinuousScalarPolicy({ debounceMs: 0 });
    const { scalar, request, update } = readingSetup(policy, {
      domain: { min: 0, max: 100, step: 10, defaultValue: null, fineStepDivisor: 10 },
      reading: { status: 'known', value: 50 },
    });
    const lease = scalar.attachRenderer();

    lease.wheel({ direction: 1, fine: false });
    expect(request).toHaveBeenCalledExactlyOnceWith(80);
    update({ reading: { status: 'known', value: 80 } });

    expect(scalar.view).toMatchObject({
      canonical: 80,
      displayed: 80,
      draft: null,
      interaction: 'idle',
    });
  });

  it('keeps Knob dispatch timing, fine increments, reset, and canonical no-ops explicit', () => {
    vi.useFakeTimers();
    const policy = createKnobContinuousScalarPolicy({ debounceMs: 50 });
    const { scalar, request } = readingSetup(policy, {
      domain: { min: 0, max: 100, step: 10, defaultValue: null, fineStepDivisor: 10 },
      reading: { status: 'known', value: 50 },
    });
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;

    lease.pointer(token, 51);
    lease.wheel({ direction: 1, fine: true });
    expect(request.mock.calls).toEqual([[51], [51]]);
    lease.pointer(token, 50);
    expect(request).toHaveBeenCalledTimes(2);

    lease.key({ key: 'ArrowRight', fine: false });
    vi.advanceTimersByTime(49);
    expect(request).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(1);
    expect(request).toHaveBeenLastCalledWith(60);

    lease.reset();
    vi.advanceTimersByTime(50);
    expect(request).toHaveBeenLastCalledWith(0);
    expect(request).toHaveBeenCalledTimes(4);

    const explicit = readingSetup(policy, {
      domain: { min: 0, max: 100, step: 10, defaultValue: 80, fineStepDivisor: 10 },
      reading: { status: 'known', value: 50 },
    });
    explicit.scalar.attachRenderer().reset();
    vi.advanceTimersByTime(50);
    expect(explicit.request).toHaveBeenCalledExactlyOnceWith(80);
    vi.useRealTimers();
  });

  it.each([0, -50, Number.NaN, 2.5, Number.POSITIVE_INFINITY])(
    'adapts invalid Bipolar keyboard hint %s without weakening the radio domain',
    (keyboardStep) => {
      const policy = createBipolarContinuousScalarPolicy({ debounceMs: 0 });
      const { scalar, request } = readingSetup(policy, {
        domain: {
          min: -100,
          max: 100,
          step: 5,
          defaultValue: 0,
          fineStepDivisor: 10,
          keyboardStep,
        },
        reading: { status: 'known', value: 0 },
      });

      expect(scalar.view).toMatchObject({
        domainValid: true,
        editable: true,
        domain: { min: -100, max: 100, step: 5, keyboardStep: 5 },
      });
      scalar.attachRenderer().key({ key: 'ArrowRight', fine: false });
      expect(request).toHaveBeenCalledExactlyOnceWith(5);
    },
  );

  it('dispatches a center-anchored draft return but suppresses an untouched boundary', () => {
    vi.useFakeTimers();
    const policy = createBipolarContinuousScalarPolicy({ debounceMs: 50 });
    const { scalar, request } = readingSetup(policy, {
      domain: {
        min: -100,
        max: 100,
        step: 5,
        defaultValue: 0,
        fineStepDivisor: 10,
        keyboardStep: 50,
      },
      reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();

    lease.key({ key: 'ArrowRight', fine: false });
    vi.advanceTimersByTime(50);
    lease.key({ key: 'ArrowLeft', fine: false });
    vi.advanceTimersByTime(50);
    expect(request.mock.calls).toEqual([[50], [0]]);

    const atBoundary = readingSetup(policy, {
      domain: {
        min: -100,
        max: 100,
        step: 5,
        defaultValue: 0,
        fineStepDivisor: 10,
        keyboardStep: 50,
      },
      reading: { status: 'known', value: 100 },
    });
    expect(atBoundary.scalar.attachRenderer().key({ key: 'ArrowRight', fine: false })).toBe(true);
    vi.advanceTimersByTime(50);
    expect(atBoundary.request).not.toHaveBeenCalled();
    vi.useRealTimers();
  });

  it('keeps Bipolar wheel scaling and fine stepping explicit', () => {
    const policy = createBipolarContinuousScalarPolicy({ debounceMs: 0 });
    const compact = { min: -100, max: 100, step: 5, defaultValue: 0, fineStepDivisor: 10 };
    const large = { min: -9_999, max: 9_999, step: 1, defaultValue: 0, fineStepDivisor: 10 };

    expect(policy.wheel(0, { direction: 1, fine: false }, compact)).toBe(5);
    expect(policy.wheel(0, { direction: 1, fine: false }, large)).toBe(44);
    expect(policy.wheel(0, { direction: 1, fine: true }, compact)).toBe(0.5);
  });

  it('refuses a Bipolar reset when the domain declares no default (MOR-2535/MOR-2909)', () => {
    vi.useFakeTimers();
    const policy = createBipolarContinuousScalarPolicy({ debounceMs: 50 });
    // MOR-2535 doctrine (the native-range policy documents it): a null
    // defaultValue means NO reset candidate — `applyCandidate` refuses a
    // null, so `lease.reset()` dispatches nothing. Falling back to 0 would
    // invent a per-lane 0 Hz default the domain never declared — the exact
    // MOR-2909 F1 hazard on the legacy PBT lanes.
    const none = readingSetup(policy, {
      domain: { min: -1200, max: 1200, step: 50, defaultValue: null, fineStepDivisor: 10 },
      reading: { status: 'known', value: 500 },
    });
    none.scalar.attachRenderer().reset();
    vi.advanceTimersByTime(60);
    expect(none.request).not.toHaveBeenCalled();

    // An explicitly declared default stays the reset target, 0 included.
    const zero = readingSetup(policy, {
      domain: { min: -1200, max: 1200, step: 50, defaultValue: 0, fineStepDivisor: 10 },
      reading: { status: 'known', value: 500 },
    });
    zero.scalar.attachRenderer().reset();
    vi.advanceTimersByTime(60);
    expect(zero.request).toHaveBeenCalledExactlyOnceWith(0);
    vi.useRealTimers();
  });

  it('makes native input immediate and tokenless without wheel or key reinterpretation', () => {
    const { scalar, request } = readingSetup(nativeRangeContinuousScalarPolicy, {
      reading: { status: 'known', value: 2_450 },
    });
    const lease = scalar.attachRenderer();
    lease.nativeInput(2_561);
    expect(request).toHaveBeenCalledExactlyOnceWith(2_600);
    expect(scalar.view).toMatchObject({
      interaction: 'native-input', canonical: 2_450, draft: 2_600, displayed: 2_600,
    });
    expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(false);
    lease.wheel({ direction: 1, fine: false });
    expect(request).toHaveBeenCalledTimes(1);

    const ambiguous = readingSetup(nativeRangeContinuousScalarPolicy, {
      domain: {
        min: 1_000_000_000_000, max: 1_000_000_000_001, step: 0.0005,
        defaultValue: null, fineStepDivisor: 10,
      },
      reading: { status: 'known', value: 1_000_000_000_000 },
    });
    ambiguous.scalar.attachRenderer().nativeInput(1_000_000_000_000.0004);
    expect(ambiguous.request).toHaveBeenCalledExactlyOnceWith(1_000_000_000_000.0005);
  });

  it('gives a rendered native range its lattice and explicit interactions', () => {
    const { scalar, request } = readingSetup(
      createRenderedNativeRangeContinuousScalarPolicy(),
      { domain: NORMALIZED_DOMAIN, reading: { status: 'known', value: 0.5 } },
    );
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;

    lease.pointer(token, 0.513);
    lease.endPointer(token);
    expect(scalar.view).toMatchObject({ draft: 0.51, interactionBase: 0.51 });

    for (const [key, fine] of [
      ['ArrowRight', true], ['ArrowUp', false], ['ArrowDown', false],
      ['ArrowLeft', false], ['Home', false], ['End', false],
    ] as const) expect(lease.key({ key, fine })).toBe(true);
    lease.reset();
    lease.wheel({ direction: -1, fine: true });

    expect(request.mock.calls).toEqual([
      [0.51], [0.52], [0.53], [0.52], [0.51], [0], [1], [0.99],
    ]);
    expect(scalar.view).toMatchObject({ draft: null, interaction: 'idle' });
  });

  it.each([
    ['exact decimal lattice point', NORMALIZED_DOMAIN, 0.7, 0.7],
    ['shifted-minimum lattice point', { ...NORMALIZED_DOMAIN, min: 0.2 }, 0.3, 0.3],
    ['negative lattice point', { ...NORMALIZED_DOMAIN, min: -1 }, -0.3, -0.3],
    ['positive half-step tie', NORMALIZED_DOMAIN, 0.705, 0.71],
    ['negative half-step tie', { ...DOMAIN, min: -1_000, max: 1_000 }, -150, -100],
    ['lower bound clamp', NORMALIZED_DOMAIN, -0.1, 0],
    ['upper bound clamp', NORMALIZED_DOMAIN, 1.1, 1],
    ['non-finite rejection', NORMALIZED_DOMAIN, Number.NaN, null],
  ] as const)('normalizes native input with stable %s behavior', (_name, domain, candidate, expected) => {
    const { scalar, request } = readingSetup(nativeRangeContinuousScalarPolicy, {
      domain,
      reading: { status: 'known', value: domain.min },
    });
    scalar.attachRenderer().nativeInput(candidate);
    if (expected === null) expect(request).not.toHaveBeenCalled();
    else expect(request).toHaveBeenCalledExactlyOnceWith(expected);
  });

  it('keeps optimistic and confirmed HBar display/base policies explicit', () => {
    const optimisticPolicy = createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 0 });
    expect(optimisticPolicy.wheel(1_000, { direction: 1, fine: false }, DOMAIN)).toBe(5_000);
    const optimistic = readingSetup(optimisticPolicy);
    const confirmed = readingSetup(
      createHBarContinuousScalarPolicy({ preview: 'confirmed', debounceMs: 0 }),
    );
    const optimisticLease = optimistic.scalar.attachRenderer();
    const confirmedLease = confirmed.scalar.attachRenderer();

    optimisticLease.wheel({ direction: 1, fine: true });
    confirmedLease.wheel({ direction: 1, fine: true });
    expect(optimistic.request).toHaveBeenCalledWith(2_410);
    expect(confirmed.request).toHaveBeenCalledWith(2_410);
    expect(optimistic.scalar.view.displayed).toBe(2_410);
    expect(optimistic.scalar.view.interactionBase).toBe(2_410);
    expect(confirmed.scalar.view.displayed).toBe(2_400);
    expect(confirmed.scalar.view.interactionBase).toBe(2_400);

    optimisticLease.key({ key: 'ArrowRight', fine: true });
    confirmedLease.key({ key: 'ArrowRight', fine: true });
    expect(optimistic.request).toHaveBeenLastCalledWith(2_420);
    expect(confirmed.request).toHaveBeenLastCalledWith(2_410);
  });

  it('suppresses HBar pointer, key, and reset at canonical but still sends boundary wheel', () => {
    const policy = createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 0 });
    const atMax = readingSetup(policy, {
      domain: { ...DOMAIN, defaultValue: 5_000 },
      reading: { status: 'known', value: 5_000 },
    });
    const lease = atMax.scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 5_000);
    expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(true);
    lease.reset();
    expect(atMax.request).not.toHaveBeenCalled();
    lease.wheel({ direction: 1, fine: false });
    expect(atMax.request).toHaveBeenCalledExactlyOnceWith(5_000);
    lease.dispose();

    const pending = commandSetup(policy, { feedback: feedback('submitted', {
      target: 2_700, requestedTarget: 2_700, lifecycleId: 'pending-target',
    }) });
    const pendingLease = pending.scalar.attachRenderer();
    const pendingToken = pendingLease.beginPointer()!;
    pendingLease.pointer(pendingToken, 2_700);
    pendingLease.pointer(pendingToken, 2_700);
    expect(pending.request.mock.calls).toEqual([[2_700]]);
    pendingLease.dispose();
  });

  it('debounces keys and lets accepted reset supersede them without delaying pointer or wheel', () => {
    vi.useFakeTimers();
    const { scalar, request } = commandSetup();
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer();
    expect(token).not.toBeNull();
    lease.pointer(token!, 2_700);
    lease.wheel({ direction: 1, fine: true });
    expect(request.mock.calls).toEqual([[2_700], [2_710]]);

    expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(true);
    expect(lease.key({ key: 'PageDown', fine: false })).toBe(false);
    lease.reset();
    expect(request).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(49);
    expect(request).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(1);
    expect(request).toHaveBeenCalledTimes(2);
    vi.useRealTimers();
  });
});

describe('continuous scalar authority and feedback reconciliation', () => {
  it('does not let an earlier native request abort a live drag on new pending feedback', () => {
    const { scalar, request, update, read } = commandSetup();
    const lease = scalar.attachRenderer();
    lease.nativeInput(2_500);
    const token = lease.beginPointer()!;
    lease.pointer(token, 2_700);

    update({ feedback: feedback('submitted', {
      target: 2_700, requestedTarget: 2_700, lifecycleId: 'life-1', transitionId: 'submitted-1',
    }) });
    expect(scalar.view.draft).toBe(2_700);
    update({ feedback: {
      ...read().feedback,
      phase: 'awaiting-confirmation',
      transitionId: 'awaiting-1',
    } });
    lease.pointer(token, 2_900);
    expect(request.mock.calls).toEqual([[2_500], [2_700], [2_900]]);
    expect(scalar.view.draft).toBe(2_900);
  });

  it('retains an ended optimistic HBar pointer through pending, then follows exact confirmation and later truth', () => {
    const initial = feedback('idle', {
      confirmed: 0.5,
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const { scalar, request, update } = commandSetup(undefined, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: initial,
    });
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 0.7);
    lease.endPointer(token);

    expect(request).toHaveBeenCalledOnce();
    expect(Math.round(request.mock.calls[0][0] * 255)).toBe(179);
    expect(scalar.view).toMatchObject({ interaction: 'idle', canonical: 0.5 });
    expect(scalar.view.draft).not.toBeNull();
    const localDraft = scalar.view.draft;

    update({ feedback: feedback('awaiting-confirmation', {
      confirmed: 0.5,
      target: 179 / 255,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-179',
      transitionId: 'rf-awaiting-179',
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({
      draft: localDraft,
      displayed: localDraft,
      target: 179 / 255,
      phase: 'awaiting-confirmation',
    });

    update({ feedback: feedback('confirmed', {
      confirmed: 179 / 255,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-179',
      transitionId: 'rf-confirmed-179',
      outcome: { phase: 'confirmed' },
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({
      draft: null, displayed: 179 / 255, canonical: 179 / 255,
    });

    update({ feedback: feedback('idle', {
      confirmed: 0.8,
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: null, displayed: 0.8, canonical: 0.8 });
  });

  it('retains a live HBar drag through synchronous feedback and hands off its latest request on release', () => {
    let current!: Extract<ContinuousScalarInput, { evidence: 'command-feedback' }>;
    const request = vi.fn<(value: number) => void>((value) => {
      const raw = Math.round(value * 255);
      current = commandInput(request, {
        domain: NORMALIZED_DOMAIN,
        command: 'set_rf_gain',
        feedback: feedback('submitted', {
          confirmed: 0.5,
          target: raw / 255,
          requestedTarget: raw / 255,
          lifecycleId: `rf-${raw}`,
          transitionId: `rf-submitted-${raw}`,
          scope: { control: 'rf-gain', receiver: 0 },
        }),
      });
    });
    current = commandInput(request, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: feedback('idle', {
        confirmed: 0.5,
        scope: { control: 'rf-gain', receiver: 0 },
      }),
    });
    const scalar = createContinuousScalar(
      () => current,
      createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 0 }),
    );
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;

    lease.pointer(token, 0.7);
    expect(scalar.view).toMatchObject({ interaction: 'pointer', target: 179 / 255 });
    expect(scalar.view.draft).not.toBeNull();
    lease.pointer(token, 0.8);
    expect(scalar.view).toMatchObject({ interaction: 'pointer', draft: 0.8, target: 0.8 });

    lease.endPointer(token);
    expect(request).toHaveBeenCalledTimes(2);
    expect(scalar.view).toMatchObject({
      interaction: 'idle', draft: 0.8, displayed: 0.8, target: 0.8,
    });

    current = commandInput(request, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: feedback('confirmed', {
        confirmed: 0.8,
        requestedTarget: 0.8,
        lifecycleId: 'rf-204',
        transitionId: 'rf-confirmed-204',
        outcome: { phase: 'confirmed' },
        scope: { control: 'rf-gain', receiver: 0 },
      }),
    });
    expect(scalar.view).toMatchObject({ interaction: 'idle', draft: null, displayed: 0.8 });
  });

  it.each([0, 50])('hands a %dms HBar key request to quantized command evidence after dispatch', (debounceMs) => {
    vi.useFakeTimers();
    const initial = feedback('idle', {
      confirmed: 0.5,
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const policy = createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs });
    const { scalar, request, update } = commandSetup(policy, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: initial,
    });
    const lease = scalar.attachRenderer();

    expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(true);
    expect(scalar.view.draft).toBe(0.51);
    update({ feedback: { ...initial, scope: { ...initial.scope } } });
    expect(scalar.view.draft).toBe(0.51);
    vi.advanceTimersByTime(debounceMs);
    expect(request).toHaveBeenCalledExactlyOnceWith(0.51);

    update({ feedback: feedback('awaiting-confirmation', {
      confirmed: 0.5,
      target: 130 / 255,
      requestedTarget: 130 / 255,
      lifecycleId: `rf-key-${debounceMs}`,
      transitionId: `rf-key-awaiting-${debounceMs}`,
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: 0.51, displayed: 0.51, target: 130 / 255 });

    update({ feedback: feedback('confirmed', {
      confirmed: 130 / 255,
      requestedTarget: 130 / 255,
      lifecycleId: `rf-key-${debounceMs}`,
      transitionId: `rf-key-confirmed-${debounceMs}`,
      outcome: { phase: 'confirmed' },
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: null, displayed: 130 / 255 });

    update({ feedback: feedback('idle', {
      confirmed: 0.8,
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ displayed: 0.8, canonical: 0.8 });
    vi.useRealTimers();
  });

  it.each([
    ['immediate exact zero', 0, 0, 0],
    ['debounced exact zero', 50, 0, 0],
    ['immediate nonzero quantized', 0, 0.7, 179 / 255],
    ['debounced nonzero quantized', 50, 0.7, 179 / 255],
  ] as const)('hands a %s HBar reset to represented command evidence', (
    _label, debounceMs, defaultValue, target,
  ) => {
    vi.useFakeTimers();
    const initial = feedback('idle', {
      confirmed: 0.5,
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const policy = createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs });
    const { scalar, request, update } = commandSetup(policy, {
      domain: { ...NORMALIZED_DOMAIN, defaultValue },
      command: 'set_rf_gain',
      feedback: initial,
    });
    const lease = scalar.attachRenderer();

    lease.reset();
    expect(scalar.view.draft).not.toBeNull();
    const localDraft = scalar.view.draft;
    vi.advanceTimersByTime(debounceMs);
    expect(request).toHaveBeenCalledOnce();
    expect(Math.round(request.mock.calls[0][0] * 255)).toBe(Math.round(defaultValue * 255));
    update({ feedback: feedback('submitted', {
      confirmed: 0.5,
      target,
      requestedTarget: target,
      lifecycleId: `rf-reset-${defaultValue}`,
      transitionId: `rf-reset-submitted-${defaultValue}`,
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: localDraft, displayed: localDraft, target });

    update({ feedback: feedback('confirmed', {
      confirmed: target,
      requestedTarget: target,
      lifecycleId: `rf-reset-${defaultValue}`,
      transitionId: `rf-reset-confirmed-${defaultValue}`,
      outcome: { phase: 'confirmed' },
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: null, displayed: target, canonical: target });

    update({ feedback: feedback('idle', {
      confirmed: 0.8,
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: null, displayed: 0.8, canonical: 0.8 });
    vi.useRealTimers();
  });

  it.each(['pointer', 'wheel', 'native-input'] as const)(
    'supersedes deferred A with accepted immediate %s B', (source) => {
      vi.useFakeTimers();
      const initial = feedback('idle', {
        confirmed: 0.5,
        scope: { control: 'rf-gain', receiver: 0 },
      });
      const { scalar, request, update } = commandSetup(undefined, {
        domain: NORMALIZED_DOMAIN,
        command: 'set_rf_gain',
        feedback: initial,
      });
      const lease = scalar.attachRenderer();
      expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(true);

      const requestedCandidate = 0.7;
      if (source === 'pointer') {
        const token = lease.beginPointer()!;
        lease.pointer(token, requestedCandidate);
        lease.endPointer(token);
      } else if (source === 'wheel') {
        lease.wheel({ direction: 1, fine: false });
      } else {
        lease.nativeInput(requestedCandidate);
      }
      expect(request).toHaveBeenCalledOnce();
      const candidate = request.mock.calls[0][0];
      vi.advanceTimersByTime(50);
      expect(request.mock.calls).toEqual([[candidate]]);

      update({ feedback: feedback('awaiting-confirmation', {
        confirmed: 0.5,
        target: candidate,
        requestedTarget: candidate,
        lifecycleId: `rf-b-${source}`,
        transitionId: `rf-b-awaiting-${source}`,
        scope: { control: 'rf-gain', receiver: 0 },
      }) });
      expect(scalar.view).toMatchObject({ target: candidate, draft: candidate });

      update({ feedback: feedback('confirmed', {
        confirmed: candidate,
        requestedTarget: candidate,
        lifecycleId: `rf-b-${source}`,
        transitionId: `rf-b-confirmed-${source}`,
        outcome: { phase: 'confirmed' },
        scope: { control: 'rf-gain', receiver: 0 },
      }) });
      expect(scalar.view.canonical).toBe(candidate);
      expect(scalar.view.draft).toBeNull();
      vi.useRealTimers();
    },
  );

  it('cancels deferred work only after a newer immediate candidate is accepted', () => {
    vi.useFakeTimers();
    const initial = feedback('idle', { confirmed: 0.5 });
    const invalid = commandSetup(undefined, { domain: NORMALIZED_DOMAIN, feedback: initial });
    const invalidLease = invalid.scalar.attachRenderer();
    invalidLease.key({ key: 'ArrowRight', fine: false });
    invalidLease.nativeInput(Number.NaN);
    vi.advanceTimersByTime(50);
    expect(invalid.request).toHaveBeenCalledExactlyOnceWith(0.51);

    const noOp = commandSetup(undefined, { domain: NORMALIZED_DOMAIN, feedback: initial });
    const noOpLease = noOp.scalar.attachRenderer();
    noOpLease.key({ key: 'ArrowRight', fine: false });
    noOpLease.nativeInput(0.5);
    vi.advanceTimersByTime(50);
    expect(noOp.request).not.toHaveBeenCalled();
    vi.useRealTimers();
  });

  it('keeps a debounced HBar B through terminal A, then hands off to represented B evidence', () => {
    vi.useFakeTimers();
    const pendingA = feedback('awaiting-confirmation', {
      confirmed: 0.5,
      target: 179 / 255,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-a',
      transitionId: 'rf-a-awaiting',
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const policy = createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 50 });
    const { scalar, request, update } = commandSetup(policy, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: pendingA,
    });
    const lease = scalar.attachRenderer();

    expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(true);
    update({ feedback: feedback('failed', {
      confirmed: 0.5,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-a',
      transitionId: 'rf-a-failed',
      outcome: { phase: 'failed', error: 'late A' },
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: 0.51, phase: 'failed' });
    vi.advanceTimersByTime(50);
    expect(request).toHaveBeenCalledExactlyOnceWith(0.51);

    update({ feedback: feedback('submitted', {
      confirmed: 0.5,
      target: 130 / 255,
      requestedTarget: 130 / 255,
      lifecycleId: 'rf-b',
      transitionId: 'rf-b-submitted',
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: 0.51, target: 130 / 255 });

    update({ feedback: feedback('confirmed', {
      confirmed: 130 / 255,
      requestedTarget: 130 / 255,
      lifecycleId: 'rf-b',
      transitionId: 'rf-b-confirmed',
      outcome: { phase: 'confirmed' },
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: null, displayed: 130 / 255 });
    vi.useRealTimers();
  });

  it('keeps HBar B through delayed terminal A after pointer end and retires only for B evidence', () => {
    const pendingA = feedback('awaiting-confirmation', {
      confirmed: 0.5,
      target: 153 / 255,
      requestedTarget: 153 / 255,
      lifecycleId: 'rf-a',
      transitionId: 'rf-a-awaiting',
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const { scalar, update } = commandSetup(undefined, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: pendingA,
    });
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 0.7);
    lease.endPointer(token);

    const delayedA = feedback('failed', {
      confirmed: 0.5,
      requestedTarget: 153 / 255,
      lifecycleId: 'rf-a',
      transitionId: 'rf-a-failed',
      outcome: { phase: 'failed', error: 'late A' },
      scope: { control: 'rf-gain', receiver: 0 },
    });
    update({ feedback: delayedA });
    expect(scalar.view.draft).not.toBeNull();
    update({ feedback: { ...delayedA, scope: { ...delayedA.scope } } });
    expect(scalar.view.draft).not.toBeNull();

    update({ feedback: feedback('submitted', {
      confirmed: 0.5,
      target: 179 / 255,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-b',
      transitionId: 'rf-b-submitted',
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ target: 179 / 255 });
    expect(scalar.view.draft).not.toBeNull();

    update({ feedback: feedback('confirmed', {
      confirmed: 179 / 255,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-b',
      transitionId: 'rf-b-confirmed',
      outcome: { phase: 'confirmed' },
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: null, displayed: 179 / 255 });
  });

  it('preserves a represented command HBar wheel draft until the 300ms hold expires', () => {
    vi.useFakeTimers();
    const initial = feedback('idle', {
      confirmed: 0.5,
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const policy = createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 50 });
    const { scalar, request, update } = commandSetup(policy, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: initial,
    });
    const lease = scalar.attachRenderer();

    lease.wheel({ direction: 1, fine: false });
    expect(request).toHaveBeenCalledExactlyOnceWith(0.56);
    update({ feedback: feedback('awaiting-confirmation', {
      confirmed: 0.5,
      target: 143 / 255,
      requestedTarget: 143 / 255,
      lifecycleId: 'rf-wheel-143',
      transitionId: 'rf-wheel-awaiting-143',
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    vi.advanceTimersByTime(299);
    expect(scalar.view).toMatchObject({ interaction: 'wheel', draft: 0.56, displayed: 0.56 });
    vi.advanceTimersByTime(1);
    expect(scalar.view).toMatchObject({ interaction: 'idle', draft: null, displayed: 0.5 });
    vi.useRealTimers();
  });

  it.each([
    ['failed', 'key'], ['timed-out', 'reset'],
    ['cancelled', 'key'], ['superseded', 'reset'],
  ] as const)(
    'cancels pre-%s %s work once and permits a fresh pointer gesture', (phase, source) => {
      vi.useFakeTimers();
      const { scalar, request, update } = commandSetup(undefined, {
        domain: { ...DOMAIN, defaultValue: 2_700 },
      });
      const lease = scalar.attachRenderer();
      const staleToken = lease.beginPointer()!;
      lease.pointer(staleToken, 2_600);
      if (source === 'key') expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(true);
      else lease.reset();
      expect(scalar.view.draft).toBe(2_700);

      const terminal = feedback(phase, {
        requestedTarget: 2_700,
        lifecycleId: 'life-1',
        transitionId: `${phase}-1`,
        outcome: { phase, error: 'radio rejected' },
      });
      update({ feedback: terminal });
      vi.advanceTimersByTime(50);
      expect(request.mock.calls).toEqual([[2_600]]);
      expect(scalar.view).toMatchObject({
        feedback: terminal,
        draft: null,
        displayed: 2_400,
        error: 'radio rejected',
        phase,
      });
      lease.pointer(staleToken, 2_900);
      const freshToken = lease.beginPointer();
      expect(freshToken).not.toBeNull();
      lease.pointer(freshToken!, 2_800);
      expect(request.mock.calls).toEqual([[2_600], [2_800]]);
      vi.useRealTimers();
    },
  );

  it('keeps every intent path live when a handled terminal outcome survives a phase change', () => {
    vi.useFakeTimers();
    const terminal = feedback('failed', {
      requestedTarget: 2_500,
      lifecycleId: 'life-retained',
      transitionId: 'failed-retained',
      outcome: { phase: 'failed', error: 'retained' },
    });
    const { scalar, request, update } = commandSetup(undefined, {
      domain: { ...DOMAIN, defaultValue: 2_700 }, feedback: terminal,
    });
    expect(scalar.view.error).toBe('retained');
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 2_600);
    update({ feedback: {
      ...terminal, phase: 'idle', busy: false, transitionId: 'idle-after-retained',
    } });
    lease.pointer(token, 2_620);
    lease.nativeInput(2_650);
    lease.wheel({ direction: 1, fine: true });
    lease.key({ key: 'ArrowRight', fine: false });
    vi.advanceTimersByTime(50);
    lease.reset();
    vi.advanceTimersByTime(50);
    expect(request.mock.calls).toEqual([[2_600], [2_620], [2_650], [2_660], [2_800], [2_700]]);
    vi.useRealTimers();
  });

  it('retires an optimistic draft when confirmation reaches it', () => {
    const { scalar, update } = commandSetup(nativeRangeContinuousScalarPolicy);
    const lease = scalar.attachRenderer();
    lease.nativeInput(2_700);
    update({ feedback: feedback('confirmed', {
      confirmed: 2_700,
      requestedTarget: 2_700,
      lifecycleId: 'life-1',
      transitionId: 'confirmed-1',
      outcome: { phase: 'confirmed' },
    }) });
    expect(scalar.view).toMatchObject({ canonical: 2_700, draft: null, displayed: 2_700, interaction: 'idle' });
  });

  it('keeps a rendered-range draft while awaiting confirmation and retires it on completion', () => {
    const { scalar, update } = commandSetup(
      createRenderedNativeRangeContinuousScalarPolicy(), {
        domain: NORMALIZED_DOMAIN,
        feedback: feedback('idle', { confirmed: 0.1 }),
      },
    );
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 0.6);
    lease.endPointer(token);

    update({ feedback: feedback('awaiting-confirmation', {
      confirmed: 0.1,
      target: 0.6,
      requestedTarget: 0.6,
      lifecycleId: 'sql-153',
      transitionId: 'sql-153-awaiting',
    }) });

    expect(scalar.view).toMatchObject({
      canonical: 0.1, draft: 0.6, displayed: 0.6, target: 0.6,
      phase: 'awaiting-confirmation', interaction: 'idle',
    });

    update({ feedback: feedback('confirmed', {
      confirmed: 0.1,
      requestedTarget: 0.6,
      lifecycleId: 'sql-153',
      transitionId: 'sql-153-confirmed',
      outcome: { phase: 'confirmed' },
    }) });

    expect(scalar.view).toMatchObject({
      canonical: 0.1, draft: null, displayed: 0.1, target: null,
      phase: 'confirmed', interaction: 'idle',
    });
  });

  it('holds the last native draft through stale pending readbacks until exact confirmation', () => {
    const shiftDomain: ScalarDomain = {
      min: -1_200, max: 1_200, step: 20, defaultValue: null, fineStepDivisor: 1,
    };
    const initial = feedback('idle', {
      confirmed: 80,
      scope: { control: 'if-shift', receiver: 0, slot: 'main' },
    });
    const { scalar, request, update } = commandSetup(nativeRangeContinuousScalarPolicy, {
      domain: shiftDomain,
      command: 'set_if_shift',
      feedback: initial,
    });
    const lease = scalar.attachRenderer();

    for (const candidate of [100, 120, 140, 160, 180, 200]) lease.nativeInput(candidate);
    expect(request.mock.calls.map(([value]) => value)).toEqual([100, 120, 140, 160, 180, 200]);
    expect(scalar.view).toMatchObject({ canonical: 80, draft: 200, displayed: 200 });

    update({ feedback: feedback('awaiting-confirmation', {
      confirmed: 160,
      target: 200,
      requestedTarget: 200,
      lifecycleId: 'if-shift-200',
      transitionId: 'if-shift-200-awaiting',
      scope: { control: 'if-shift', receiver: 0, slot: 'main' },
    }) });
    expect(scalar.view).toMatchObject({ canonical: 160, draft: 200, displayed: 200 });

    update({ feedback: feedback('confirmed', {
      confirmed: 200,
      requestedTarget: 200,
      lifecycleId: 'if-shift-200',
      transitionId: 'if-shift-200-confirmed',
      outcome: { phase: 'confirmed' },
      scope: { control: 'if-shift', receiver: 0, slot: 'main' },
    }) });
    expect(scalar.view).toMatchObject({ canonical: 200, draft: null, displayed: 200 });
  });

  it.each(['failed', 'timed-out'] as const)(
    'clears the last native draft through the %s terminal branch before completion', (phase) => {
      const shiftDomain: ScalarDomain = {
        min: -1_200, max: 1_200, step: 20, defaultValue: null, fineStepDivisor: 1,
      };
      const { scalar, update } = commandSetup(nativeRangeContinuousScalarPolicy, {
        domain: shiftDomain,
        command: 'set_if_shift',
        feedback: feedback('idle', {
          confirmed: 80,
          scope: { control: 'if-shift', receiver: 0, slot: 'main' },
        }),
      });
      const lease = scalar.attachRenderer();
      lease.nativeInput(200);

      update({ feedback: feedback('awaiting-confirmation', {
        confirmed: 160,
        target: 200,
        requestedTarget: 200,
        lifecycleId: 'if-shift-200',
        transitionId: 'if-shift-200-awaiting',
        scope: { control: 'if-shift', receiver: 0, slot: 'main' },
      }) });
      expect(scalar.view).toMatchObject({ canonical: 160, draft: 200, displayed: 200 });

      update({ feedback: feedback(phase, {
        confirmed: 160,
        requestedTarget: 200,
        lifecycleId: 'if-shift-200',
        transitionId: `if-shift-200-${phase}`,
        busy: true,
        scope: { control: 'if-shift', receiver: 0, slot: 'main' },
      }) });
      expect(scalar.view).toMatchObject({
        canonical: 160, draft: null, displayed: 160, phase, busy: true,
      });
    },
  );

  it('keeps a native draft through newly represented quantized command evidence and follows later truth', () => {
    const initial = feedback('idle', {
      confirmed: 0.5,
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const { scalar, update } = commandSetup(nativeRangeContinuousScalarPolicy, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: initial,
    });
    const lease = scalar.attachRenderer();
    lease.nativeInput(0.7);
    const localDraft = scalar.view.draft;
    expect(localDraft).not.toBeNull();

    update({ feedback: { ...initial, scope: { ...initial.scope } } });
    expect(scalar.view.draft).toBe(localDraft);

    update({ feedback: feedback('awaiting-confirmation', {
      confirmed: 0.5,
      target: 179 / 255,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-179',
      transitionId: 'rf-awaiting-179',
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({
      draft: localDraft,
      displayed: localDraft,
      target: 179 / 255,
      canonical: 0.5,
      phase: 'awaiting-confirmation',
      interaction: 'native-input',
    });

    update({ feedback: feedback('confirmed', {
      confirmed: 179 / 255,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-179',
      transitionId: 'rf-confirmed-179',
      outcome: { phase: 'confirmed' },
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ canonical: 179 / 255, draft: null });
    update({ feedback: feedback('idle', {
      confirmed: 204 / 255,
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ canonical: 0.8, draft: null, displayed: 0.8 });
  });

  it('keeps request B while terminal A is retained or cloned, then hands off only to B evidence', () => {
    const terminalA = feedback('confirmed', {
      confirmed: 0.5,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-a',
      transitionId: 'rf-a-confirmed',
      outcome: { phase: 'confirmed' },
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const { scalar, update } = commandSetup(nativeRangeContinuousScalarPolicy, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: terminalA,
    });
    const lease = scalar.attachRenderer();
    expect(scalar.view.phase).toBe('confirmed');
    lease.nativeInput(0.8);
    expect(scalar.view.draft).toBe(0.8);

    update({ feedback: { ...terminalA, scope: { ...terminalA.scope } } });
    expect(scalar.view).toMatchObject({ draft: 0.8, phase: 'confirmed' });

    update({ feedback: feedback('submitted', {
      confirmed: 0.5,
      target: 204 / 255,
      requestedTarget: 204 / 255,
      lifecycleId: 'rf-b',
      transitionId: 'rf-b-submitted',
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({
      draft: 0.8,
      displayed: 0.8,
      target: 0.8,
      phase: 'submitted',
      interaction: 'native-input',
    });
  });

  it('keeps request B when delayed terminal A arrives before B feedback', () => {
    const pendingA = feedback('awaiting-confirmation', {
      confirmed: 0.5,
      target: 179 / 255,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-a',
      transitionId: 'rf-a-awaiting',
      scope: { control: 'rf-gain', receiver: 0 },
    });
    const { scalar, update } = commandSetup(nativeRangeContinuousScalarPolicy, {
      domain: NORMALIZED_DOMAIN,
      command: 'set_rf_gain',
      feedback: pendingA,
    });
    const lease = scalar.attachRenderer();
    lease.nativeInput(0.8);
    expect(scalar.view.draft).toBe(0.8);

    update({ feedback: feedback('failed', {
      confirmed: 0.5,
      requestedTarget: 179 / 255,
      lifecycleId: 'rf-a',
      transitionId: 'rf-a-failed',
      outcome: { phase: 'failed', error: 'late A' },
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({ draft: 0.8, phase: 'failed' });

    update({ feedback: feedback('submitted', {
      confirmed: 0.5,
      target: 204 / 255,
      requestedTarget: 204 / 255,
      lifecycleId: 'rf-b',
      transitionId: 'rf-b-submitted',
      scope: { control: 'rf-gain', receiver: 0 },
    }) });
    expect(scalar.view).toMatchObject({
      draft: 0.8, displayed: 0.8, target: 0.8, phase: 'submitted',
    });
  });

  it('reconciles reading updates as canonical values, not invented authority sessions', () => {
    const { scalar, request, update } = readingSetup();
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 2_700);
    update({ reading: { status: 'known', value: 2_500 } });
    expect(scalar.view).toMatchObject({ canonical: 2_500, draft: 2_700 });
    lease.pointer(token, 2_800);
    expect(request.mock.calls).toEqual([[2_700], [2_800]]);
  });
});

describe('continuous scalar deferred work', () => {
  it('invalidates pending work when a valid domain becomes invalid', () => {
    vi.useFakeTimers();
    const { scalar, request, update } = readingSetup();
    const lease = scalar.attachRenderer();
    lease.key({ key: 'ArrowRight', fine: false });

    update({ domain: { ...DOMAIN, max: Number.NEGATIVE_INFINITY } });
    expect(scalar.view).toMatchObject({
      canonical: 2_400,
      displayed: 2_400,
      domainValid: false,
      editable: false,
      draft: null,
    });
    vi.advanceTimersByTime(50);
    expect(request).not.toHaveBeenCalled();
    vi.useRealTimers();
  });

  it('dispatches a debounced candidate through the current request callback', () => {
    vi.useFakeTimers();
    const original = vi.fn<(value: number) => void>();
    const replacement = vi.fn<(value: number) => void>();
    let current = readingInput(original);
    const scalar = createContinuousScalar(
      () => current,
      createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 50 }),
    );
    const lease = scalar.attachRenderer();
    lease.key({ key: 'ArrowRight', fine: false });
    current = { ...current, request: replacement };
    vi.advanceTimersByTime(50);
    expect(original).not.toHaveBeenCalled();
    expect(replacement).toHaveBeenCalledExactlyOnceWith(2_500);
    vi.useRealTimers();
  });

  it.each([
    ['provider', { feedback: feedback('idle', { providerGeneration: 4 }) }],
    ['epoch', { feedback: feedback('idle', { sessionEpoch: 8 }) }],
    ['receiver', { feedback: feedback('idle', { scope: { control: 'filter-width', receiver: 1, slot: 'main' } }) }],
    ['control', { feedback: feedback('idle', { scope: { control: 'other', receiver: 0, slot: 'main' } }) }],
    ['slot', { feedback: feedback('idle', { scope: { control: 'filter-width', receiver: 0, slot: 'sub' } }) }],
    ['command', { command: 'set_other' }],
    ['domain', { domain: { ...DOMAIN, max: 4_000 } }],
    ['availability', { feedback: feedback('unavailable', { confirmed: null }) }],
  ] as const)('drops command debounce after %s replacement', (_label, replacement) => {
    vi.useFakeTimers();
    const { scalar, request, update } = commandSetup();
    const lease = scalar.attachRenderer();
    lease.key({ key: 'ArrowRight', fine: false });
    update(replacement);
    vi.advanceTimersByTime(50);
    expect(request).not.toHaveBeenCalled();
    expect(scalar.view.draft).toBeNull();
    vi.useRealTimers();
  });

  it('invalidates draft, lease, and announcement memory on provider replacement without a null read', () => {
    const terminal = feedback('failed', {
      requestedTarget: 2_500, lifecycleId: 'old-provider',
      transitionId: 'old-provider-failed', outcome: { phase: 'failed' },
    });
    const { scalar, update } = commandSetup(nativeRangeContinuousScalarPolicy, {
      feedback: terminal,
    });
    const stale = scalar.attachRenderer();
    expect(stale.view).toMatchObject({
      presentation: { currentStatus: 'Failed: 2500' },
      announcement: 'Failed: 2500',
    });
    expect(stale.view).toMatchObject({
      presentation: { currentStatus: 'Failed: 2500' },
      announcement: null,
    });
    const staleToken = stale.beginPointer()!;
    stale.pointer(staleToken, 2_700);
    expect(scalar.view.draft).toBe(2_700);

    update({ feedback: feedback('idle', { providerGeneration: 4 }) });
    expect(scalar.view).toMatchObject({
      draft: null,
      presentation: { currentStatus: null },
      announcement: null,
    });
    stale.pointer(staleToken, 2_800);
    expect(scalar.view.draft).toBeNull();
    stale.nativeInput(2_900);
    expect(scalar.view.draft).toBe(2_900);
  });

  it.each([
    ['provider', { feedback: feedback('idle', { providerGeneration: 4 }) }, null, null, null],
    ['session', { feedback: feedback('idle', { sessionEpoch: 8 }) }, null, null, null],
    ['scope', {
      feedback: feedback('failed', {
        scope: { control: 'filter-width', receiver: 1, slot: 'main' },
        requestedTarget: 2_600,
        transitionId: 'new-scope-failed',
        outcome: { phase: 'failed', error: 'new receiver rejected' },
      }),
    }, 'Failed: 2600', 'new receiver rejected', 'Failed: 2600'],
    ['domain', { domain: { ...DOMAIN, max: 4_000 }, feedback: feedback('idle') }, null, null, null],
    ['availability', {
      feedback: feedback('unavailable', { confirmed: null, availability: 'unavailable' }),
    }, 'Control unavailable', null, null],
  ] as const)(
    'projects only current facts after %s replacement',
    (_label, replacement, expectedStatus, expectedError, expectedAnnouncement) => {
      const { scalar, update } = commandSetup(nativeRangeContinuousScalarPolicy, {
        feedback: feedback('failed', {
          requestedTarget: 2_500,
          transitionId: 'old-failed',
          outcome: { phase: 'failed', error: 'old failure' },
        }),
      });
      expect(scalar.view.presentation?.currentStatus).toBe('Failed: 2500');

      update(replacement);

      const replaced = scalar.view;
      expect(replaced.presentation?.currentStatus).toBe(expectedStatus);
      expect(replaced.presentation?.currentStatus).not.toBe('Failed: 2500');
      expect(replaced.error).toBe(expectedError);
      expect(replaced.announcement).toBe(expectedAnnouncement);
    },
  );

  it('removes current command status when authority changes to an unknown reading', () => {
    const request = vi.fn<(value: number) => void>();
    let current: ContinuousScalarInput = commandInput(request, {
      feedback: feedback('failed', {
        requestedTarget: 2_500,
        transitionId: 'command-failed',
        outcome: { phase: 'failed', error: 'radio rejected' },
      }),
    });
    const scalar = createContinuousScalar(() => current, nativeRangeContinuousScalarPolicy);
    expect(scalar.view.presentation?.currentStatus).toBe('Failed: 2500');

    current = readingInput(request, { reading: { status: 'unknown' } });

    expect(scalar.view).toMatchObject({
      evidence: 'reading', canonical: null, presentation: null, announcement: null, error: null,
    });
  });

  it.each([
    ['owner', { ownerKey: 'filter-width:sub' }],
    ['knownness', { reading: { status: 'unknown' as const } }],
    ['domain', { domain: { ...DOMAIN, step: 50 } }],
    ['enabled gate', { enabled: false }],
  ] as const)('drops reading debounce after %s replacement', (_label, replacement) => {
    vi.useFakeTimers();
    const { scalar, request, update } = readingSetup();
    const lease = scalar.attachRenderer();
    lease.key({ key: 'ArrowRight', fine: false });
    update(replacement);
    vi.advanceTimersByTime(50);
    expect(request).not.toHaveBeenCalled();
    expect(scalar.view.draft).toBeNull();
    vi.useRealTimers();
  });

  it('restarts one wheel hold and actively reconciles at expiry', () => {
    vi.useFakeTimers();
    const { scalar, request, update } = readingSetup();
    const lease = scalar.attachRenderer();
    lease.wheel({ direction: 1, fine: true });
    vi.advanceTimersByTime(200);
    lease.wheel({ direction: 1, fine: true });
    update({ reading: { status: 'known', value: 2_500 } });
    vi.advanceTimersByTime(299);
    expect(scalar.view).toMatchObject({ interaction: 'wheel', draft: 2_420, displayed: 2_420 });
    vi.advanceTimersByTime(1);
    expect(scalar.view).toMatchObject({ interaction: 'idle', draft: null, displayed: 2_500 });
    expect(request.mock.calls).toEqual([[2_410], [2_420]]);
    vi.useRealTimers();
  });

  it('reconciles a rejected Bipolar wheel draft to current canonical state at expiry', () => {
    vi.useFakeTimers();
    const policy = createBipolarContinuousScalarPolicy({ debounceMs: 50 });
    const { scalar, request } = readingSetup(policy, {
      domain: { min: -100, max: 100, step: 5, defaultValue: 0, fineStepDivisor: 10 },
      reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();

    lease.wheel({ direction: 1, fine: false });
    expect(request).toHaveBeenCalledExactlyOnceWith(5);
    expect(scalar.view).toMatchObject({ interaction: 'wheel', draft: 5, displayed: 5 });
    vi.advanceTimersByTime(300);
    expect(scalar.view).toMatchObject({ interaction: 'idle', draft: null, displayed: 0 });
    vi.useRealTimers();
  });
});

describe('continuous scalar renderer leases and cleanup', () => {
  it('fences renderer occurrences without replacing or exposing the raw owner', () => {
    vi.useFakeTimers();
    try {
      const { scalar, request } = readingSetup();
      const occurrenceA1 = Object.freeze({ id: 'A' });
      const occurrenceB = Object.freeze({ id: 'B' });
      const occurrenceA2 = Object.freeze({ id: 'A' });
      let currentOccurrence: object = occurrenceA1;
      const seatA1 = createContinuousScalarRendererSeat(
        scalar,
        () => currentOccurrence === occurrenceA1,
      );
      const leaseA1 = seatA1.attachRenderer();
      const tokenA1 = leaseA1.beginPointer()!;

      expect(seatA1.view).toEqual(scalar.view);
      expect('destroy' in seatA1).toBe(false);
      leaseA1.pointer(tokenA1, 2_600);
      leaseA1.key({ key: 'ArrowRight', fine: false });
      currentOccurrence = occurrenceB;
      vi.advanceTimersByTime(50);
      expect(request).toHaveBeenCalledExactlyOnceWith(2_600);

      const seatB = createContinuousScalarRendererSeat(
        scalar,
        () => currentOccurrence === occurrenceB,
      );
      const leaseB = seatB.attachRenderer();
      const staleLateLease = seatA1.attachRenderer();
      seatA1.cancel('authority');
      leaseA1.cancel('authority');
      expect(leaseA1.beginPointer()).toBeNull();
      leaseA1.pointer(tokenA1, 3_000);
      leaseA1.endPointer(tokenA1);
      leaseA1.cancelPointer(tokenA1);
      leaseA1.nativeInput(3_100);
      leaseA1.wheel({ direction: 1, fine: false });
      expect(leaseA1.key({ key: 'ArrowRight', fine: false })).toBe(false);
      leaseA1.reset();
      leaseA1.dispose();
      staleLateLease.nativeInput(3_500);
      leaseB.key({ key: 'ArrowRight', fine: false });
      expect(scalar.view.draft).toBe(2_500);
      seatA1.cancel('authority');
      expect(scalar.view.draft).toBe(2_500);
      vi.advanceTimersByTime(50);
      expect(request.mock.calls).toEqual([[2_600], [2_500]]);

      currentOccurrence = occurrenceA2;
      const seatA2 = createContinuousScalarRendererSeat(
        scalar,
        () => currentOccurrence === occurrenceA2,
      );
      const leaseA2 = seatA2.attachRenderer();
      seatA1.attachRenderer().nativeInput(3_600);
      leaseB.nativeInput(3_700);
      leaseA2.nativeInput(3_800);
      expect(request.mock.calls).toEqual([[2_600], [2_500], [3_800]]);
      expect(scalar.view.canonical).toBe(2_400);
    } finally {
      vi.useRealTimers();
    }
  });

  it('makes replaced renderer callbacks and stale gesture tokens inert', () => {
    vi.useFakeTimers();
    const { scalar, request } = readingSetup();
    const rendererA = scalar.attachRenderer();
    const tokenA = rendererA.beginPointer()!;
    rendererA.pointer(tokenA, 2_700);
    rendererA.key({ key: 'ArrowRight', fine: false });

    const rendererB = scalar.attachRenderer();
    expect(scalar.view).toMatchObject({ draft: null, interaction: 'idle' });
    rendererA.pointer(tokenA, 3_000);
    rendererA.nativeInput(3_100);
    rendererA.wheel({ direction: 1, fine: false });
    rendererA.reset();
    rendererA.dispose();
    vi.advanceTimersByTime(100);
    expect(request.mock.calls).toEqual([[2_700]]);

    const tokenB = rendererB.beginPointer()!;
    rendererB.pointer(tokenA, 3_200);
    rendererB.pointer(tokenB, 2_900);
    expect(request.mock.calls).toEqual([[2_700], [2_900]]);
    vi.useRealTimers();
  });

  it('destroy clears timers and permanently forbids future intents', () => {
    vi.useFakeTimers();
    const { scalar, request } = readingSetup();
    const lease = scalar.attachRenderer();
    lease.key({ key: 'ArrowRight', fine: false });
    lease.wheel({ direction: 1, fine: true });
    scalar.destroy();
    vi.advanceTimersByTime(1_000);
    lease.nativeInput(3_000);
    lease.wheel({ direction: 1, fine: true });
    lease.reset();
    expect(request.mock.calls).toEqual([[2_510]]);
    expect(scalar.attachRenderer().beginPointer()).toBeNull();
    vi.useRealTimers();
  });
});

const NB_LEVEL_DOMAIN: ScalarDomain = {
  min: 0,
  max: 255,
  step: 1,
  defaultValue: null,
  fineStepDivisor: 1,
};

const DEDUPE_FIXTURES = [
  [
    'rendered-native-range command feedback'
    + ' (DspScalarHost, RfFrontEndInstrumentHost, CwKeyerInstrumentHost)',
    () => {
      const setup = commandSetup(createRenderedNativeRangeContinuousScalarPolicy(), {
        domain: NB_LEVEL_DOMAIN,
        feedback: feedback('idle', { confirmed: 100 }),
      });
      return {
        scalar: setup.scalar,
        request: setup.request,
        setCanonical: (value: number) =>
          setup.update({ feedback: feedback('idle', { confirmed: value }) }),
      };
    },
  ],
  [
    'hbar-optimistic reading (RxAudioInstrumentHost, TxAuxScalarHost)',
    () => {
      const setup = readingSetup(
        createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 0 }),
        { domain: NB_LEVEL_DOMAIN, reading: { status: 'known', value: 100 } },
      );
      return {
        scalar: setup.scalar,
        request: setup.request,
        setCanonical: (value: number) => setup.update({ reading: { status: 'known', value } }),
      };
    },
  ],
] as const;

describe('continuous scalar dispatch deduplication', () => {
  it.each(['replaced', 'lost'] as const)(
    'reoffers the pointer candidate before pointerup when its pending lifecycle is %s',
    (change) => {
      const { scalar, request, update } = commandSetup(
        createRenderedNativeRangeContinuousScalarPolicy(), {
          domain: NB_LEVEL_DOMAIN,
          feedback: feedback('idle', { confirmed: 100 }),
        },
      );
      const lease = scalar.attachRenderer();
      const token = lease.beginPointer()!;
      lease.pointer(token, 138);
      update({ feedback: feedback('queued', {
        confirmed: 100, target: 138, requestedTarget: 138, lifecycleId: 'A',
      }) });
      lease.pointer(token, 138);
      expect(request.mock.calls).toEqual([[138]]);

      update({ feedback: change === 'replaced'
        ? feedback('queued', {
          confirmed: 100, target: 140, requestedTarget: 140, lifecycleId: 'B',
        })
        : feedback('idle', { confirmed: 100 }) });
      lease.pointer(token, 138);
      lease.pointer(token, 138);
      lease.endPointer(token);
      lease.pointer(token, 140);

      expect(request.mock.calls).toEqual([[138], [138]]);
      expect(scalar.view.canonical).toBe(100);
      expect(scalar.view.interaction).toBe('idle');
    },
  );

  it('keeps pointer deduplication through own lifecycle progress and delayed older feedback', () => {
    const older = feedback('queued', {
      confirmed: 100, target: 120, requestedTarget: 120, lifecycleId: 'older',
    });
    const { scalar, request, update } = commandSetup(
      createRenderedNativeRangeContinuousScalarPolicy(), {
        domain: NB_LEVEL_DOMAIN, feedback: older,
      },
    );
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 138);

    for (const phase of ['queued', 'dispatched', 'awaiting-confirmation'] as const) {
      update({ feedback: feedback(phase, {
        confirmed: 100, target: 138, requestedTarget: 138, lifecycleId: 'A',
      }) });
      lease.pointer(token, 138);
      update({ feedback: older });
      lease.pointer(token, 138);
    }
    update({ feedback: feedback('failed', {
      ...older, phase: 'failed', busy: false, outcome: { phase: 'failed' },
    }) });
    lease.pointer(token, 138);
    update({ feedback: feedback('confirmed', {
      confirmed: 138, requestedTarget: 138, lifecycleId: 'A',
      outcome: { phase: 'confirmed' },
    }) });
    lease.pointer(token, 138);
    update({ feedback: feedback('idle', { confirmed: 138 }) });
    lease.pointer(token, 138);
    lease.endPointer(token);

    expect(request.mock.calls).toEqual([[138]]);
    expect(scalar.view.canonical).toBe(138);
  });

  it.each(DEDUPE_FIXTURES)('sends one command per distinct pointer value with %s', (_name, make) => {
    const { scalar, request } = make();
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;

    for (let index = 0; index < 25; index += 1) lease.pointer(token, 138);
    expect(request.mock.calls).toEqual([[138]]);

    for (let index = 0; index < 3; index += 1) lease.pointer(token, 139);
    expect(request.mock.calls).toEqual([[138], [139]]);

    lease.pointer(token, 138);
    expect(request.mock.calls).toEqual([[138], [139], [138]]);
  });

  it.each(DEDUPE_FIXTURES)('re-sends a repeated value in a later gesture with %s', (_name, make) => {
    const { scalar, request } = make();
    const lease = scalar.attachRenderer();
    const first = lease.beginPointer()!;
    lease.pointer(first, 138);
    lease.pointer(first, 138);
    lease.endPointer(first);
    const second = lease.beginPointer()!;
    lease.pointer(second, 138);

    expect(request.mock.calls).toEqual([[138], [138]]);
  });

  it.each(DEDUPE_FIXTURES)(
    're-sends a repeated value after the canonical value changes from outside with %s',
    (_name, make) => {
      const { scalar, request, setCanonical } = make();
      const lease = scalar.attachRenderer();
      const token = lease.beginPointer()!;
      lease.pointer(token, 138);
      lease.pointer(token, 138);
      setCanonical(140);
      lease.pointer(token, 138);

      expect(request.mock.calls).toEqual([[138], [138]]);
    },
  );

  it.each(DEDUPE_FIXTURES)(
    're-sends a repeated value after another source dispatched a different one with %s',
    (_name, make) => {
      const { scalar, request } = make();
      const lease = scalar.attachRenderer();
      const token = lease.beginPointer()!;
      lease.pointer(token, 138);
      lease.wheel({ direction: 1, fine: false });
      lease.pointer(token, 138);

      expect(request).toHaveBeenCalledTimes(3);
      expect(request.mock.calls[1]![0]).not.toBe(138);
      expect(request).toHaveBeenLastCalledWith(138);
      lease.dispose();
    },
  );

  it('keeps the first gesture candidate equal to canonical dispatching under dispatchesCanonical',
    () => {
      const setup = commandSetup(createRenderedNativeRangeContinuousScalarPolicy(), {
        domain: NB_LEVEL_DOMAIN,
        feedback: feedback('idle', { confirmed: 100 }),
      });
      const lease = setup.scalar.attachRenderer();
      const token = lease.beginPointer()!;

      lease.pointer(token, 100);
      expect(setup.request.mock.calls).toEqual([[100]]);
      lease.pointer(token, 100);
      expect(setup.request.mock.calls).toEqual([[100]]);
    });
});

// ── MOR-1691: on-release dispatch bounds a gesture to one committed request ──
//
// The radio passband rows (PBT inner/outer, IF shift) must not stream one
// intent per pointer move onto the CAT wire. A policy whose pointer/native
// dispatch mode is 'on-release' holds every intermediate candidate as the
// gesture-local draft and dispatches exactly ONE request when the gesture
// commits: `endPointer` for a pointer drag, `nativeChange` for a native
// range's `change` event. Cancellation discards the candidate; an authority
// change between draft and release fences the commit.
describe('on-release dispatch (MOR-1691)', () => {
  const PASSBAND_DOMAIN: ScalarDomain = {
    min: -1_200, max: 1_200, step: 50, defaultValue: 0, fineStepDivisor: 10,
  };
  const onReleaseBipolar = () => createBipolarContinuousScalarPolicy({
    debounceMs: 50, pointerDispatch: 'on-release',
  });

  it('holds every pointer move as the draft and dispatches exactly one request on release', () => {
    const { scalar, request } = readingSetup(onReleaseBipolar(), {
      domain: PASSBAND_DOMAIN, reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;

    for (const value of [50, 100, 150, 200, 250, 300]) {
      lease.pointer(token, value);
      expect(lease.view.displayed).toBe(value);
      expect(lease.view.draft).toBe(value);
    }
    expect(request).not.toHaveBeenCalled();

    lease.endPointer(token);
    expect(request).toHaveBeenCalledExactlyOnceWith(300);

    // A later gesture is its own committed request — the bounding is per
    // gesture, not a one-shot latch.
    const second = lease.beginPointer()!;
    lease.pointer(second, 350);
    lease.endPointer(second);
    expect(request.mock.calls).toEqual([[300], [350]]);
  });

  it('discards the deferred candidate when the pointer gesture is cancelled', () => {
    const { scalar, request } = readingSetup(onReleaseBipolar(), {
      domain: PASSBAND_DOMAIN, reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 300);
    lease.cancelPointer(token);
    expect(request).not.toHaveBeenCalled();

    const next = lease.beginPointer()!;
    lease.pointer(next, 100);
    lease.endPointer(next);
    expect(request).toHaveBeenCalledExactlyOnceWith(100);
  });

  it('keeps an endPointer with no deferred candidate inert', () => {
    const { scalar, request } = readingSetup(onReleaseBipolar(), {
      domain: PASSBAND_DOMAIN, reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.endPointer(token);
    expect(request).not.toHaveBeenCalled();
  });

  it('suppresses a pointer release back onto the untouched canonical value', () => {
    const { scalar, request } = readingSetup(onReleaseBipolar(), {
      domain: PASSBAND_DOMAIN, reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 200);
    lease.pointer(token, 0);
    lease.endPointer(token);
    expect(request).not.toHaveBeenCalled();
  });

  it('native input defers to the change commit: one request per committed gesture', () => {
    const { scalar, request } = readingSetup(nativeRangeCommitOnReleaseContinuousScalarPolicy, {
      domain: PASSBAND_DOMAIN, reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();

    for (const value of [50, 100, 150, 200]) {
      lease.nativeInput(value);
      expect(lease.view.displayed).toBe(value);
    }
    expect(request).not.toHaveBeenCalled();

    lease.nativeChange();
    expect(request).toHaveBeenCalledExactlyOnceWith(200);
  });

  it('keeps a native change with no deferred candidate inert', () => {
    const { scalar, request } = readingSetup(nativeRangeCommitOnReleaseContinuousScalarPolicy, {
      domain: PASSBAND_DOMAIN, reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();
    lease.nativeChange();
    expect(request).not.toHaveBeenCalled();
  });

  it('fences the deferred commit when the command authority changes before release', () => {
    const { scalar, request, update } = commandSetup(onReleaseBipolar(), {
      domain: PASSBAND_DOMAIN,
      feedback: feedback('idle', { confirmed: 0 }),
    });
    const lease = scalar.attachRenderer();
    const token = lease.beginPointer()!;
    lease.pointer(token, 300);
    update({ feedback: feedback('idle', { confirmed: 0, sessionEpoch: 8 }) });
    lease.endPointer(token);
    expect(request).not.toHaveBeenCalled();
  });

  describe('a native gesture belongs to the receiver and session it started on (MOR-7265)', () => {
    const SUB = { control: 'filter-width', receiver: 1, slot: 'main' } as const;

    it.each([
      ['receiver', feedback('idle', { scope: SUB })],
      ['session', feedback('idle', { sessionEpoch: 8 })],
      ['provider', feedback('idle', { providerGeneration: 4 })],
    ])('sends nothing of the drag after the %s changed, and the next press works', (_name, next) => {
      const { scalar, request, update } = commandSetup(nativeRangeContinuousScalarPolicy);
      const lease = scalar.attachRenderer();
      lease.beginNative();
      lease.nativeInput(2_600);
      update({ feedback: next });
      lease.nativeInput(2_800);
      lease.nativeChange();
      expect(request.mock.calls).toEqual([[2_600]]);

      lease.beginNative();
      lease.nativeInput(3_000);
      expect(request.mock.calls).toEqual([[2_600], [3_000]]);
    });

    it('commits nothing on release when the receiver changed in an on-release drag', () => {
      const { scalar, request, update } = commandSetup(nativeRangeCommitOnReleaseContinuousScalarPolicy);
      const lease = scalar.attachRenderer();
      lease.beginNative();
      lease.nativeInput(2_600);
      update({ feedback: feedback('idle', { scope: SUB }) });
      lease.nativeInput(2_800);
      lease.nativeChange();
      expect(request).not.toHaveBeenCalled();
    });

    it('a press that changed nothing does not block a later press on another receiver', () => {
      const { scalar, request, update } = commandSetup(nativeRangeContinuousScalarPolicy);
      const lease = scalar.attachRenderer();
      lease.beginNative();
      update({ feedback: feedback('idle', { scope: SUB }) });
      lease.beginNative();
      lease.nativeInput(2_500);
      expect(request).toHaveBeenCalledExactlyOnceWith(2_500);
    });
  });

  it('keeps the keyboard caller debounce unchanged under an on-release pointer', () => {
    vi.useFakeTimers();
    const { scalar, request } = readingSetup(onReleaseBipolar(), {
      domain: PASSBAND_DOMAIN, reading: { status: 'known', value: 0 },
    });
    const lease = scalar.attachRenderer();
    lease.key({ key: 'ArrowRight', fine: false });
    vi.advanceTimersByTime(49);
    expect(request).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(request).toHaveBeenCalledExactlyOnceWith(50);
    vi.useRealTimers();
  });

  it('keeps the native-range reset immediate: the default dispatches with no release gesture', () => {
    const { scalar, request } = readingSetup(nativeRangeCommitOnReleaseContinuousScalarPolicy, {
      domain: PASSBAND_DOMAIN, reading: { status: 'known', value: 500 },
    });
    const lease = scalar.attachRenderer();
    lease.reset();
    expect(request).toHaveBeenCalledExactlyOnceWith(0);
    // The reset left no deferred candidate behind for a later commit.
    lease.nativeChange();
    expect(request).toHaveBeenCalledTimes(1);
  });
});

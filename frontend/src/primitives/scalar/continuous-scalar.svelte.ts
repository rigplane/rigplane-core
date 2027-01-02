import {
  projectControlFeedbackPresentation,
  type ControlFeedbackPresentation,
  type ControlFeedbackPresentationInput,
  type ControlFeedbackPresentationState,
  type PresentationPhase,
} from '../control-feedback/control-feedback-presentation';
import { clamp, handleKeyboardStep, snapToStep } from './value-control-core';

export type ScalarPhase = PresentationPhase;

export interface ScalarDomain {
  readonly min: number;
  readonly max: number;
  readonly step: number;
  readonly defaultValue: number | null;
  readonly fineStepDivisor: number;
  readonly keyboardStep?: number;
}

export interface CommandScalarFeedback extends ControlFeedbackPresentationInput<number> {
  readonly busy: boolean;
  readonly availability: 'available' | 'unavailable';
  readonly lifecycleId: string | null;
  readonly providerGeneration?: number | null;
  readonly sessionEpoch: number;
  readonly scope: Readonly<{ control: string; receiver: 0 | 1; slot?: string }>;
  readonly repeatPolicy: 'latest-target-wins';
}

export type ScalarReading =
  | Readonly<{ status: 'known'; value: number }>
  | Readonly<{ status: 'unknown' }>;

interface ContinuousScalarInputBase {
  readonly domain: ScalarDomain;
  readonly enabled: boolean;
  readonly request: (value: number) => void;
}

export interface CommandFeedbackScalarInput extends ContinuousScalarInputBase {
  readonly evidence: 'command-feedback';
  readonly feedback: Readonly<CommandScalarFeedback>;
  readonly command: string;
}

export interface ReadingScalarInput extends ContinuousScalarInputBase {
  readonly evidence: 'reading';
  readonly reading: ScalarReading;
  readonly ownerKey: string;
}

export type ContinuousScalarInput = CommandFeedbackScalarInput | ReadingScalarInput;
export type ScalarSource = 'native-input' | 'pointer' | 'wheel' | 'keyboard' | 'reset';
/**
 * When to hand the candidate to `request`. `'immediate'` dispatches on the
 * event itself; `{debounceMs}` trailing-dispatches after that much event
 * silence; `'on-release'` (MOR-1691) holds the candidate as the
 * gesture-local draft and dispatches exactly once when the gesture commits
 * — `endPointer` for a pointer drag, `nativeChange` for a native range's
 * `change` event — so a drag streams no per-move requests.
 */
export type ScalarDispatchMode = 'immediate' | 'on-release' | Readonly<{ debounceMs: number }>;
export interface ScalarStepInput { readonly direction: -1 | 1; readonly fine: boolean; readonly steps?: number }
export interface ScalarKeyInput { readonly key: string; readonly fine: boolean }
export interface ScalarDispatchContext {
  readonly canonical: number;
  readonly interactionBase: number;
}

export interface ContinuousScalarPolicy {
  readonly name: string;
  readonly preview: 'optimistic' | 'confirmed';
  resolveKeyboardStep?(domain: ScalarDomain): number | undefined;
  normalize(value: number, domain: ScalarDomain): number | null;
  wheel(current: number, event: ScalarStepInput, domain: ScalarDomain): number | null;
  key(current: number, event: ScalarKeyInput, domain: ScalarDomain): number | null;
  reset(domain: ScalarDomain): number | null;
  dispatch(source: ScalarSource): ScalarDispatchMode;
  dispatchesCanonical(
    source: ScalarSource,
    context?: Readonly<ScalarDispatchContext>,
    domain?: ScalarDomain,
  ): boolean;
  readonly wheelIdleMs: 0 | 300;
  describeTarget(value: number): string;
}

export interface ContinuousScalarViewBase {
  readonly interactionEpoch?: number;
  readonly domain: Readonly<ScalarDomain>;
  readonly domainValid: boolean;
  readonly canonical: number | null;
  readonly draft: number | null;
  readonly displayed: number | null;
  readonly interactionBase: number | null;
  readonly editable: boolean;
  readonly busy: boolean;
  readonly interaction: 'idle' | ScalarSource;
}

export type ContinuousScalarView = Readonly<ContinuousScalarViewBase & (
  | Readonly<{
    evidence: 'command-feedback';
    feedback: Readonly<CommandScalarFeedback>;
    confirmed: number | null;
    target: number | null;
    requested: number | null;
    phase: ScalarPhase;
    error: string | null;
    presentation: Readonly<ControlFeedbackPresentation>;
    announcement: string | null;
  }>
  | Readonly<{
    evidence: 'reading';
    reading: ScalarReading;
    confirmed: null;
    target: null;
    requested: null;
    phase: null;
    error: null;
    presentation: null;
    announcement: null;
  }>
)>;

export interface ContinuousScalarRendererLease {
  readonly view: Readonly<ContinuousScalarView>;
  beginPointer(): number | null;
  pointer(token: number, candidate: number): void;
  endPointer(token: number): void;
  cancelPointer(token: number): void;
  /** Pointer or key press on a native range: what it changes belongs to the receiver and session
   * of this moment. A press that changes nothing fires no `change`, so the next press replaces it. */
  beginNative(): void;
  nativeInput(candidate: number): void;
  /** MOR-1691: the native range's `change` commit — under an `'on-release'`
   * dispatch mode this is what hands the held gesture candidate to
   * `request`. It also ends the gesture of `beginNative`. */
  nativeChange(): void;
  wheel(event: ScalarStepInput): void;
  key(event: ScalarKeyInput): boolean;
  reset(): void;
  cancel(reason: 'authority'): void;
  dispose(): void;
}

export interface ContinuousScalarRendererSeat {
  readonly view: Readonly<ContinuousScalarView>;
  attachRenderer(): ContinuousScalarRendererLease;
  cancel(reason: 'authority'): void;
}

/** @internal */
export interface ContinuousScalarBinding {
  readonly view: Readonly<ContinuousScalarView>;
  attachRenderer(isCurrent?: () => boolean): ContinuousScalarRendererLease;
  cancel(reason: 'authority' | 'availability' | 'terminal' | 'owner-dispose'): void;
  destroy(): void;
}

const finite = (value: number | null | undefined): boolean =>
  value === null || value === undefined || Number.isFinite(value);

function validDomain(domain: ScalarDomain): boolean {
  return Number.isFinite(domain.min) && Number.isFinite(domain.max) && domain.max >= domain.min
    && Number.isFinite(domain.step) && domain.step > 0
    && Number.isFinite(domain.fineStepDivisor) && domain.fineStepDivisor > 0
    && finite(domain.defaultValue)
    && (domain.keyboardStep === undefined
      || (Number.isFinite(domain.keyboardStep) && domain.keyboardStep > 0));
}

function snap(value: number, domain: ScalarDomain, quantum: number): number | null {
  if (!validDomain(domain) || !Number.isFinite(value) || !Number.isFinite(quantum) || quantum <= 0) {
    return null;
  }
  return clamp(snapToStep(value, quantum, domain.min), domain.min, domain.max);
}

export function createHBarContinuousScalarPolicy(
  options: Readonly<{
    preview: 'optimistic' | 'confirmed';
    debounceMs: number;
    describeTarget?: (value: number) => string;
  }>,
): Readonly<ContinuousScalarPolicy> {
  const debounce = options.debounceMs > 0
    ? Object.freeze({ debounceMs: options.debounceMs })
    : 'immediate';
  const policy: ContinuousScalarPolicy = {
    name: `hbar-${options.preview}`,
    preview: options.preview,
    normalize: (value, domain) => snap(value, domain, domain.step / domain.fineStepDivisor),
    wheel: (current, event, domain) => {
      if (event.steps !== undefined) return nativeWheelStep(current, event, domain);
      const quantum = event.fine
        ? domain.step / domain.fineStepDivisor
        : domain.step * 4 * Math.max(1, Math.ceil((domain.max - domain.min) / 255));
      return snap(current + event.direction * quantum, domain, quantum);
    },
    key: (current, event, domain) => handleKeyboardStep(
      current,
      event.key,
      domain.keyboardStep ?? domain.step,
      domain.fineStepDivisor,
      domain.min,
      domain.max,
      event.fine,
    ),
    reset: (domain) => domain.defaultValue ?? domain.min,
    dispatch: (source) => source === 'keyboard' || source === 'reset' ? debounce : 'immediate',
    dispatchesCanonical: (source) => source === 'wheel',
    wheelIdleMs: 300,
    describeTarget: options.describeTarget ?? String,
  };
  return Object.freeze(policy);
}

export function createDiscreteContinuousScalarPolicy(
  options: Readonly<{
    debounceMs: number;
    describeTarget?: (value: number) => string;
  }>,
): Readonly<ContinuousScalarPolicy> {
  const debounce = options.debounceMs > 0
    ? Object.freeze({ debounceMs: options.debounceMs })
    : 'immediate';
  const policy: ContinuousScalarPolicy = {
    name: 'discrete',
    preview: 'optimistic',
    resolveKeyboardStep: () => undefined,
    normalize: (value, domain) => Number.isFinite(value)
      ? clamp(value, domain.min, domain.max) : null,
    wheel: (current, event, domain) => {
      if (event.steps !== undefined) return nativeWheelStep(current, event, domain);
      const quantum = event.fine ? domain.step / domain.fineStepDivisor : domain.step;
      return snap(current + event.direction * quantum, domain, quantum);
    },
    key: (current, event, domain) => handleKeyboardStep(
      current,
      event.key,
      domain.step,
      domain.fineStepDivisor,
      domain.min,
      domain.max,
      event.fine,
    ),
    reset: (domain) => domain.defaultValue,
    dispatch: (source) => source === 'keyboard' || source === 'reset' ? debounce : 'immediate',
    dispatchesCanonical: (source) => source === 'wheel',
    wheelIdleMs: 300,
    describeTarget: options.describeTarget ?? String,
  };
  return Object.freeze(policy);
}

export function createKnobContinuousScalarPolicy(
  options: Readonly<{
    debounceMs: number;
    describeTarget?: (value: number) => string;
  }>,
): Readonly<ContinuousScalarPolicy> {
  const debounce = options.debounceMs > 0
    ? Object.freeze({ debounceMs: options.debounceMs })
    : 'immediate';
  const policy: ContinuousScalarPolicy = {
    name: 'knob',
    preview: 'confirmed',
    resolveKeyboardStep: () => undefined,
    normalize: (value, domain) => snap(value, domain, domain.step / domain.fineStepDivisor),
    wheel: (current, event, domain) => {
      if (event.steps !== undefined) return nativeWheelStep(current, event, domain);
      const quantum = event.fine ? domain.step / domain.fineStepDivisor : domain.step * 4;
      return snap(current + event.direction * quantum, domain, quantum);
    },
    key: (current, event, domain) => handleKeyboardStep(
      current,
      event.key,
      domain.step,
      domain.fineStepDivisor,
      domain.min,
      domain.max,
      event.fine,
    ),
    reset: (domain) => domain.defaultValue ?? domain.min,
    dispatch: (source) => source === 'keyboard' || source === 'reset' ? debounce : 'immediate',
    dispatchesCanonical: () => false,
    wheelIdleMs: 0,
    describeTarget: options.describeTarget ?? String,
  };
  return Object.freeze(policy);
}

function bipolarLatticeCompatible(increment: number, domain: ScalarDomain): boolean {
  return Number.isFinite(increment)
    && increment > 0
    && Number.isFinite(domain.step)
    && domain.step > 0
    && Number.isInteger(increment / domain.step);
}

function bipolarKeyboardStep(
  current: number,
  key: string,
  increment: number,
  domain: ScalarDomain,
): number | null {
  const center = domain.defaultValue ?? 0;
  switch (key) {
    case 'ArrowRight':
    case 'ArrowUp':
      return clamp(center + Math.round((current + increment - center) / increment) * increment,
        domain.min, domain.max);
    case 'ArrowLeft':
    case 'ArrowDown':
      return clamp(center + Math.round((current - increment - center) / increment) * increment,
        domain.min, domain.max);
    case 'Home':
      return domain.min;
    case 'End':
      return domain.max;
    default:
      return null;
  }
}

export function createBipolarContinuousScalarPolicy(
  options: Readonly<{
    debounceMs: number;
    /** MOR-1691: `'on-release'` bounds a pointer drag to one committed
     * request (dispatch at `endPointer`); the default `'immediate'` keeps
     * the H0 contract every existing consumer was accepted under. */
    pointerDispatch?: 'immediate' | 'on-release';
    describeTarget?: (value: number) => string;
  }>,
): Readonly<ContinuousScalarPolicy> {
  const debounce = options.debounceMs > 0
    ? Object.freeze({ debounceMs: options.debounceMs })
    : 'immediate';
  const pointerMode: ScalarDispatchMode = options.pointerDispatch === 'on-release'
    ? 'on-release' : 'immediate';
  const policy: ContinuousScalarPolicy = {
    name: 'bipolar',
    preview: 'optimistic',
    resolveKeyboardStep: (domain) => domain.keyboardStep === undefined
      || bipolarLatticeCompatible(domain.keyboardStep, domain)
      || !Number.isFinite(domain.step) || domain.step <= 0
      ? domain.keyboardStep
      : domain.step,
    normalize: (value, domain) => Number.isFinite(value)
      ? clamp(value, domain.min, domain.max) : null,
    wheel: (current, event, domain) => {
      if (event.steps !== undefined) return nativeWheelStep(current, event, domain);
      const stepsInRange = Math.max(1, (domain.max - domain.min) / domain.step);
      const multiplier = stepsInRange > 500 ? Math.round(stepsInRange / 240) : 1;
      const quantum = event.fine
        ? domain.step / domain.fineStepDivisor
        : domain.step * multiplier;
      return clamp(snapToStep(current + event.direction * quantum, quantum, domain.min),
        domain.min, domain.max);
    },
    key: (current, event, domain) => {
      if (domain.keyboardStep === undefined) {
        return handleKeyboardStep(
          current, event.key, domain.step, domain.fineStepDivisor,
          domain.min, domain.max, event.fine,
        );
      }
      const requested = event.fine
        ? domain.keyboardStep / domain.fineStepDivisor
        : domain.keyboardStep;
      const increment = bipolarLatticeCompatible(requested, domain) ? requested : domain.step;
      return bipolarKeyboardStep(current, event.key, increment, domain);
    },
    // MOR-2535/MOR-2909: a null defaultValue means NO reset candidate —
    // `applyCandidate` refuses a null, so `lease.reset()` dispatches
    // nothing (the same doctrine the native-range policy documents).
    // Falling back to 0 would invent a per-lane 0 Hz default the domain
    // never declared — the MOR-2909 F1 hazard on the legacy PBT lanes.
    reset: (domain) => domain.defaultValue,
    dispatch: (source) => source === 'pointer'
      ? pointerMode
      : source === 'keyboard' || source === 'reset' ? debounce : 'immediate',
    dispatchesCanonical: (source, context, domain) => source === 'wheel'
      || (source === 'keyboard' && domain?.keyboardStep !== undefined
        && context !== undefined
        && !Object.is(context.interactionBase, context.canonical)),
    wheelIdleMs: 300,
    describeTarget: options.describeTarget ?? String,
  };
  return Object.freeze(policy);
}

function nativeWheelStep(current: number, event: ScalarStepInput, domain: ScalarDomain): number | null {
  const steps = event.steps;
  if (steps === undefined || !Number.isInteger(steps) || steps < 1 || steps > 8) return null;
  return snap(current + event.direction * domain.step * steps, domain, domain.step);
}

function nativeLatticeCandidate(value: number, domain: ScalarDomain): boolean {
  if (!validDomain(domain) || !Number.isFinite(value)
    || value < domain.min || value > domain.max) return false;
  const offset = value - domain.min;
  const index = Math.round(offset / domain.step);
  const product = index * domain.step;
  const errorBound = Number.EPSILON * (
    Math.abs(value) + Math.abs(domain.min) + Math.abs(offset) + Math.abs(product)
  );
  return Number.isFinite(offset) && Number.isSafeInteger(index) && Number.isFinite(product)
    && Number.isFinite(errorBound) && errorBound < domain.step / 2
    && Math.abs(offset - product) <= errorBound;
}

const nativeRangePolicy: ContinuousScalarPolicy = {
  name: 'native-range',
  preview: 'optimistic',
  normalize: (value, domain) => nativeLatticeCandidate(value, domain)
    ? value : snap(value, domain, domain.step),
  wheel: () => null,
  key: () => null,
  // MOR-2535 review round: a missing `defaultValue` means NO reset candidate
  // — `applyCandidate` refuses a null, so `lease.reset()` dispatches nothing.
  // Falling back to `domain.min` would invent a default the domain never
  // declared (its renderer would jump to the end stop and send it).
  reset: (domain) => domain.defaultValue,
  dispatch: () => 'immediate',
  dispatchesCanonical: () => true,
  wheelIdleMs: 0,
  describeTarget: String,
};
export const nativeRangeContinuousScalarPolicy: Readonly<ContinuousScalarPolicy> =
  Object.freeze(nativeRangePolicy);

/** MOR-1691: the native-range contract with a BOUNDED dispatch — every
 * `input` during a drag stays the gesture-local draft and exactly one
 * request leaves the control at the `change` commit (a pointer drag, a
 * touch drag and a committed keyboard step each end in exactly one
 * `change`), so the radio sees no per-move write stream. The Filter Width
 * row keeps the immediate singleton above (its own accepted contract). */
const nativeRangeCommitOnReleasePolicy: ContinuousScalarPolicy = {
  ...nativeRangePolicy,
  name: 'native-range-commit-on-release',
  // Only the gesture sources defer to the release commit — reset (the
  // IF-shift double-click), wheel and keyboard keep the base immediate
  // contract, since no release gesture would ever hand their candidate
  // to `request`.
  dispatch: (source) => source === 'native-input' || source === 'pointer' ? 'on-release' : 'immediate',
};
export const nativeRangeCommitOnReleaseContinuousScalarPolicy: Readonly<ContinuousScalarPolicy> =
  Object.freeze(nativeRangeCommitOnReleasePolicy);

export function createRenderedNativeRangeContinuousScalarPolicy(): Readonly<ContinuousScalarPolicy> {
  const policy: ContinuousScalarPolicy = {
    name: 'rendered-native-range',
    preview: 'optimistic',
    normalize: nativeRangePolicy.normalize,
    wheel: (current, event, domain) => event.steps !== undefined ? nativeWheelStep(current, event, domain) : snap(
      current + event.direction * domain.step, domain, domain.step,
    ),
    key: (current, event, domain) => handleKeyboardStep(
      current, event.key, domain.step, 1, domain.min, domain.max, false,
    ),
    reset: () => null,
    dispatch: () => 'immediate',
    dispatchesCanonical: () => true,
    wheelIdleMs: 0,
    describeTarget: String,
  };
  return Object.freeze(policy);
}

type AuthorityIdentity = readonly (string | number | boolean | null | undefined)[];
type LocalCommandRequest = Readonly<{
  observedLifecycleId: string | null;
  dispatched: boolean;
  representedLifecycleId: string | null;
}>;
/** A candidate held by an `'on-release'` dispatch mode until its gesture
 * commits (`endPointer`/`nativeChange`) — MOR-1691. Carries the exact
 * validity context the debounced timer path uses, so a release after an
 * authority change or renderer replacement stays inert. The source is the
 * `ScalarSource` the policy deferred; the on-release policies select it
 * only for the gesture sources, the only ones with a release commit. */
type PendingRelease = Readonly<{
  candidate: number;
  authority: AuthorityIdentity;
  generation: number;
  renderer: number;
  isCurrent: () => boolean;
  source: ScalarSource;
}>;

function authorityOf(input: Readonly<ContinuousScalarInput>): AuthorityIdentity {
  const domain = input.domain;
  const shared = [
    input.evidence, input.enabled, domain.min, domain.max, domain.step,
    domain.defaultValue, domain.fineStepDivisor, domain.keyboardStep,
  ] as const;
  if (input.evidence === 'command-feedback') {
    const providerGeneration = input.feedback.providerGeneration;
    return Object.freeze([
      ...shared, input.command,
      typeof providerGeneration === 'number' && Number.isSafeInteger(providerGeneration)
        && providerGeneration >= 0 ? providerGeneration : null,
      input.feedback.sessionEpoch, input.feedback.availability,
      input.feedback.scope.control, input.feedback.scope.receiver, input.feedback.scope.slot,
    ]);
  }
  return Object.freeze([...shared, input.ownerKey, input.reading.status]);
}

function sameAuthority(left: AuthorityIdentity | null, right: AuthorityIdentity): boolean {
  return left !== null && left.length === right.length
    && left.every((value, index) => Object.is(value, right[index]));
}

function canonicalOf(input: Readonly<ContinuousScalarInput>): number | null {
  if (input.evidence === 'reading') {
    return input.reading.status === 'known' && Number.isFinite(input.reading.value)
      ? input.reading.value : null;
  }
  const value = input.feedback.confirmed;
  return input.feedback.availability === 'available' && value !== null && Number.isFinite(value)
    ? value : null;
}

function validCommandFeedback(feedback: Readonly<CommandScalarFeedback>): boolean {
  return finite(feedback.target) && finite(feedback.requestedTarget)
    && Number.isFinite(feedback.sessionEpoch)
    && (feedback.scope.receiver === 0 || feedback.scope.receiver === 1);
}

function editable(input: Readonly<ContinuousScalarInput>): boolean {
  if (!input.enabled || !validDomain(input.domain) || canonicalOf(input) === null) return false;
  return input.evidence === 'reading' || validCommandFeedback(input.feedback);
}

function snapshotDomain(domain: ScalarDomain): Readonly<ScalarDomain> {
  const common = {
    min: domain.min,
    max: domain.max,
    step: domain.step,
    defaultValue: domain.defaultValue,
    fineStepDivisor: domain.fineStepDivisor,
  };
  return Object.freeze(domain.keyboardStep === undefined
    ? common
    : { ...common, keyboardStep: domain.keyboardStep });
}

const TERMINAL_FAILURES: ReadonlySet<ScalarPhase> = new Set([
  'failed', 'timed-out', 'cancelled', 'superseded',
]);

function terminalIdentity(input: Readonly<ContinuousScalarInput>): AuthorityIdentity | null {
  if (input.evidence === 'reading') return null;
  const outcomePhase = input.feedback.outcome?.phase;
  const phase = outcomePhase !== undefined && TERMINAL_FAILURES.has(outcomePhase)
    ? outcomePhase
    : TERMINAL_FAILURES.has(input.feedback.phase) ? input.feedback.phase : null;
  return phase === null ? null : Object.freeze([
    ...authorityOf(input), input.feedback.lifecycleId ?? input.feedback.transitionId, phase,
  ]);
}

/** @internal */
export function createContinuousScalar(
  read: () => Readonly<ContinuousScalarInput>,
  policy: Readonly<ContinuousScalarPolicy>,
): ContinuousScalarBinding {
  let draft = $state<number | null>(null);
  let interaction = $state<'idle' | ScalarSource>('idle');
  let draftCanonical: number | null = null;
  let lastAuthority: AuthorityIdentity | null = null;
  let handledTerminal: AuthorityIdentity | null = null;
  let activeRenderer: number | null = null;
  let rendererSequence = 0;
  let gestureSequence = 0;
  let activeGesture: { renderer: number; token: number } | null = null;
  let nativeGesture: AuthorityIdentity | null = null;
  let debounceTimer: ReturnType<typeof setTimeout> | null = null;
  let wheelTimer: ReturnType<typeof setTimeout> | null = null;
  let invalidationGeneration = 0;
  let presentationState: Readonly<ControlFeedbackPresentationState> = {
    announcedTransitionIds: [],
  };
  let localCommandRequest: LocalCommandRequest | null = null;
  let lastDispatch: Readonly<{ value: number; canonical: number }> | null = null;
  let pendingRelease: PendingRelease | null = null;
  let destroyed = false;

  function clearTimers(): void {
    if (debounceTimer !== null) clearTimeout(debounceTimer);
    if (wheelTimer !== null) clearTimeout(wheelTimer);
    debounceTimer = null;
    wheelTimer = null;
  }

  function clearTransient(): void {
    invalidationGeneration += 1;
    clearTimers();
    draft = null;
    draftCanonical = null;
    interaction = 'idle';
    activeGesture = null;
    localCommandRequest = null;
    lastDispatch = null;
    pendingRelease = null;
  }

  function reconcile(input: Readonly<ContinuousScalarInput>): void {
    const authority = authorityOf(input);
    if (lastAuthority !== null && !sameAuthority(lastAuthority, authority)) {
      clearTransient();
      handledTerminal = null;
      presentationState = { announcedTransitionIds: [] };
    }
    lastAuthority = authority;
    if (lastDispatch !== null) {
      const canonical = canonicalOf(input);
      if (!Object.is(canonical, lastDispatch.canonical)) {
        lastDispatch = Object.is(canonical, lastDispatch.value)
          ? { value: lastDispatch.value, canonical: lastDispatch.value }
          : null;
      }
    }
    const requestSnapshot = localCommandRequest;
    const representedLifecycleId = requestSnapshot !== null
      && requestSnapshot.dispatched
      && requestSnapshot.representedLifecycleId === null
      && input.evidence === 'command-feedback'
      && input.feedback.lifecycleId !== null
      && input.feedback.lifecycleId !== requestSnapshot.observedLifecycleId
      ? input.feedback.lifecycleId : null;
    if (representedLifecycleId !== null && requestSnapshot !== null) {
      localCommandRequest = { ...requestSnapshot, representedLifecycleId };
    }
    const representedRequest = localCommandRequest;
    const representedLifecycle = representedRequest?.representedLifecycleId ?? null;
    const feedback = input.evidence === 'command-feedback' ? input.feedback : null;
    const representedLifecycleIsComplete = representedLifecycle !== null
      && feedback !== null
      && feedback.lifecycleId === representedLifecycle
      && (!feedback.busy || feedback.outcome !== null);
    const representedLifecycleIsGone = representedLifecycle !== null
      && feedback !== null
      && ((!feedback.busy && feedback.lifecycleId === null)
        || (feedback.lifecycleId !== null
          && feedback.lifecycleId !== representedLifecycle
          && feedback.lifecycleId !== representedRequest?.observedLifecycleId));
    if (representedLifecycleIsGone) lastDispatch = null;
    const representedLifecycleRetiresDraft = representedRequest !== null
      && representedRequest.representedLifecycleId !== null
      && (representedLifecycleIsComplete || representedLifecycleIsGone);
    if (representedLifecycleRetiresDraft
      && activeGesture === null && interaction !== 'wheel' && debounceTimer === null) {
      draft = null;
      draftCanonical = null;
      interaction = 'idle';
      localCommandRequest = null;
    }
    const belongsToObservedOlderLifecycle = localCommandRequest !== null
      && localCommandRequest.observedLifecycleId !== null
      && input.evidence === 'command-feedback'
      && input.feedback.lifecycleId === localCommandRequest.observedLifecycleId;
    const terminal = terminalIdentity(input);
    if (terminal !== null && !sameAuthority(handledTerminal, terminal)) {
      if (!belongsToObservedOlderLifecycle) clearTransient();
      handledTerminal = terminal;
    } else if (input.evidence === 'command-feedback') {
      if (draft !== null && !belongsToObservedOlderLifecycle
        && Object.is(canonicalOf(input), draft)) {
        draft = null;
        draftCanonical = null;
        localCommandRequest = null;
        if (interaction !== 'pointer' && interaction !== 'wheel') interaction = 'idle';
      }
    } else if (draft !== null && interaction !== 'pointer' && interaction !== 'wheel'
      && !Object.is(canonicalOf(input), draftCanonical)) {
      draft = null;
      draftCanonical = null;
      interaction = 'idle';
    }
  }

  function current(): Readonly<ContinuousScalarInput> {
    const source = read();
    const keyboardStep = policy.resolveKeyboardStep === undefined
      ? source.domain.keyboardStep
      : policy.resolveKeyboardStep(source.domain);
    const domain = Object.is(keyboardStep, source.domain.keyboardStep)
      ? source.domain
      : { ...source.domain, keyboardStep };
    const input = domain === source.domain ? source : { ...source, domain };
    reconcile(input);
    return input;
  }

  function rendererIsCurrent(renderer: number, isCurrent: () => boolean): boolean {
    if (destroyed || renderer !== activeRenderer) return false;
    if (isCurrent()) return true;
    clearTransient();
    activeRenderer = null;
    return false;
  }

  function dispatch(
    candidate: number,
    authority: AuthorityIdentity,
    generation: number,
    renderer: number,
    isCurrent: () => boolean,
  ): void {
    if (!rendererIsCurrent(renderer, isCurrent)) return;
    const input = current();
    if (!destroyed && generation === invalidationGeneration
      && rendererIsCurrent(renderer, isCurrent)
      && sameAuthority(authority, authorityOf(input)) && editable(input)) {
      localCommandRequest = input.evidence === 'command-feedback'
        ? {
          observedLifecycleId: input.feedback.lifecycleId,
          dispatched: true,
          representedLifecycleId: null,
        }
        : null;
      const canonical = canonicalOf(input);
      if (canonical !== null) lastDispatch = { value: candidate, canonical };
      input.request(candidate);
    }
  }

  function applyCandidate(
    renderer: number,
    isCurrent: () => boolean,
    source: ScalarSource,
    candidate: number | null,
  ): boolean {
    if (!rendererIsCurrent(renderer, isCurrent)) return false;
    const input = current();
    if (!rendererIsCurrent(renderer, isCurrent) || !editable(input) || candidate === null) return false;
    const normalized = policy.normalize(candidate, input.domain);
    if (normalized === null || !Number.isFinite(normalized)
      || normalized < input.domain.min || normalized > input.domain.max) return false;
    const authority = authorityOf(input);
    const generation = invalidationGeneration;
    const canonical = canonicalOf(input);
    const base = interactionBase(input);
    if (canonical === null || base === null) return false;
    if (debounceTimer !== null) clearTimeout(debounceTimer);
    debounceTimer = null;
    draft = normalized;
    draftCanonical = canonical;
    interaction = source;
    if (!policy.dispatchesCanonical(source, {
      canonical,
      interactionBase: base,
    }, input.domain) && Object.is(normalized, draftCanonical)) {
      draft = null;
      draftCanonical = null;
      localCommandRequest = null;
      // A candidate suppressed here commits nothing — an earlier held
      // release candidate from the same gesture is stale (MOR-1691).
      pendingRelease = null;
      if (source !== 'pointer') interaction = 'idle';
      return true;
    }
    if (source === 'pointer' && lastDispatch !== null
      && Object.is(normalized, lastDispatch.value)) {
      pendingRelease = null;
      return true;
    }
    localCommandRequest = input.evidence === 'command-feedback'
      ? {
        observedLifecycleId: input.feedback.lifecycleId,
        dispatched: false,
        representedLifecycleId: null,
      }
      : null;
    const mode = policy.dispatch(source);
    if (mode === 'immediate') {
      dispatch(normalized, authority, generation, renderer, isCurrent);
    } else if (mode === 'on-release') {
      pendingRelease = { candidate: normalized, authority, generation, renderer, isCurrent, source };
    } else {
      debounceTimer = setTimeout(() => {
        debounceTimer = null;
        dispatch(normalized, authority, generation, renderer, isCurrent);
      }, mode.debounceMs);
    }
    return true;
  }

  /** Hands an `'on-release'` candidate held for `source` to the same
   * validated dispatch path the debounced timer uses (MOR-1691). A stale
   * generation, a replaced renderer or a changed authority leaves it
   * inert; no pending candidate is a no-op. */
  function commitRelease(source: PendingRelease['source']): void {
    const pending = pendingRelease;
    if (pending === null || pending.source !== source) return;
    pendingRelease = null;
    dispatch(pending.candidate, pending.authority, pending.generation, pending.renderer, pending.isCurrent);
  }

  function interactionBase(input: Readonly<ContinuousScalarInput>): number | null {
    return policy.preview === 'optimistic' && draft !== null ? draft : canonicalOf(input);
  }

  function viewOf(input: Readonly<ContinuousScalarInput>): Readonly<ContinuousScalarView> {
    const canonical = canonicalOf(input);
    const displayed = policy.preview === 'optimistic' && draft !== null ? draft : canonical;
    const common = {
      interactionEpoch: invalidationGeneration,
      domain: snapshotDomain(input.domain),
      domainValid: validDomain(input.domain),
      canonical,
      draft,
      displayed,
      interactionBase: interactionBase(input),
      editable: editable(input),
      busy: input.evidence === 'command-feedback' ? input.feedback.busy : false,
      interaction,
    } as const;
    if (input.evidence === 'reading') {
      return Object.freeze({
        ...common,
        evidence: 'reading' as const,
        reading: input.reading,
        confirmed: null,
        target: null,
        requested: null,
        phase: null,
        error: null,
        presentation: null,
        announcement: null,
      });
    }
    const presentation = projectControlFeedbackPresentation(
      input.feedback, presentationState, policy.describeTarget,
    );
    presentationState = presentation.state;
    return Object.freeze({
      ...common,
      evidence: 'command-feedback' as const,
      feedback: input.feedback,
      confirmed: canonical,
      target: input.feedback.target,
      requested: input.feedback.requestedTarget,
      phase: input.feedback.phase,
      error: input.feedback.outcome?.error ?? null,
      presentation,
      announcement: presentation.politeAnnouncement?.message ?? null,
    });
  }

  function makeLease(
    renderer: number,
    isCurrent: () => boolean,
  ): ContinuousScalarRendererLease {
    return {
      get view() { return viewOf(current()); },
      beginPointer(): number | null {
        if (!rendererIsCurrent(renderer, isCurrent)) return null;
        const input = current();
        if (!rendererIsCurrent(renderer, isCurrent) || !editable(input)) return null;
        localCommandRequest = null;
        lastDispatch = null;
        const token = ++gestureSequence;
        activeGesture = { renderer, token };
        interaction = 'pointer';
        return token;
      },
      pointer(token: number, candidate: number): void {
        if (!rendererIsCurrent(renderer, isCurrent)) return;
        current();
        if (activeGesture?.renderer === renderer && activeGesture.token === token) {
          applyCandidate(renderer, isCurrent, 'pointer', candidate);
        }
      },
      endPointer(token: number): void {
        if (!rendererIsCurrent(renderer, isCurrent)) return;
        current();
        if (activeGesture?.renderer !== renderer || activeGesture.token !== token) return;
        activeGesture = null;
        interaction = 'idle';
        // MOR-1691: an on-release pointer candidate commits with the
        // gesture's end — exactly one request per drag.
        commitRelease('pointer');
        current();
      },
      cancelPointer(token: number): void {
        if (!rendererIsCurrent(renderer, isCurrent)) return;
        current();
        if (activeGesture?.renderer === renderer && activeGesture.token === token) clearTransient();
      },
      beginNative(): void {
        if (rendererIsCurrent(renderer, isCurrent)) nativeGesture = authorityOf(current());
      },
      nativeInput(candidate: number): void {
        // The browser keeps a drag alive across a receiver change; its rest is not for the new receiver.
        if (nativeGesture !== null && !sameAuthority(nativeGesture, authorityOf(current()))) return;
        applyCandidate(renderer, isCurrent, 'native-input', candidate);
      },
      nativeChange(): void {
        if (!rendererIsCurrent(renderer, isCurrent)) return;
        nativeGesture = null;
        current();
        commitRelease('native-input');
      },
      wheel(event: ScalarStepInput): void {
        if (!rendererIsCurrent(renderer, isCurrent)) return;
        const input = current();
        if (!rendererIsCurrent(renderer, isCurrent) || !editable(input)) return;
        const base = interactionBase(input);
        if (base === null
          || !applyCandidate(renderer, isCurrent, 'wheel', policy.wheel(base, event, input.domain))) return;
        if (policy.wheelIdleMs === 0) {
          draft = null;
          draftCanonical = null;
          interaction = 'idle';
          localCommandRequest = null;
        } else {
          if (wheelTimer !== null) clearTimeout(wheelTimer);
          const authority = authorityOf(input);
          wheelTimer = setTimeout(() => {
            wheelTimer = null;
            if (!rendererIsCurrent(renderer, isCurrent)) return;
            const latest = current();
            if (rendererIsCurrent(renderer, isCurrent)
              && sameAuthority(authority, authorityOf(latest))) {
              draft = null;
              draftCanonical = null;
              interaction = 'idle';
              localCommandRequest = null;
            }
          }, policy.wheelIdleMs);
        }
      },
      key(event: ScalarKeyInput): boolean {
        if (!rendererIsCurrent(renderer, isCurrent)) return false;
        const input = current();
        if (!rendererIsCurrent(renderer, isCurrent) || !editable(input)) return false;
        const base = interactionBase(input);
        if (base === null) return false;
        const candidate = policy.key(base, event, input.domain);
        if (candidate === null) return false;
        return applyCandidate(renderer, isCurrent, 'keyboard', candidate);
      },
      reset(): void {
        if (!rendererIsCurrent(renderer, isCurrent)) return;
        const input = current();
        if (rendererIsCurrent(renderer, isCurrent) && editable(input))
          applyCandidate(renderer, isCurrent, 'reset', policy.reset(input.domain));
      },
      cancel(): void {
        if (rendererIsCurrent(renderer, isCurrent)) clearTransient();
      },
      dispose(): void {
        if (!rendererIsCurrent(renderer, isCurrent)) return;
        clearTransient();
        activeRenderer = null;
      },
    };
  }

  return {
    get view() { return viewOf(current()); },
    attachRenderer(isCurrent = () => true): ContinuousScalarRendererLease {
      if (!destroyed && activeRenderer !== null) clearTransient();
      const renderer = ++rendererSequence;
      if (!destroyed) activeRenderer = renderer;
      return makeLease(renderer, isCurrent);
    },
    cancel(): void { clearTransient(); },
    destroy(): void {
      if (destroyed) return;
      destroyed = true;
      clearTransient();
      activeRenderer = null;
    },
  };
}

function inactiveRendererLease(
  readView: () => Readonly<ContinuousScalarView>,
): ContinuousScalarRendererLease {
  return Object.freeze({
    get view() { return readView(); },
    beginPointer: () => null,
    pointer: () => {},
    endPointer: () => {},
    cancelPointer: () => {},
    beginNative: () => {},
    nativeInput: () => {},
    nativeChange: () => {},
    wheel: () => {},
    key: () => false,
    reset: () => {},
    cancel: () => {},
    dispose: () => {},
  });
}

/** @internal */
export function createContinuousScalarRendererSeat(
  owner: ContinuousScalarBinding,
  isCurrent: () => boolean,
): ContinuousScalarRendererSeat {
  let attachment: ContinuousScalarRendererLease | null = null;
  return Object.freeze({
    get view() { return owner.view; },
    attachRenderer(): ContinuousScalarRendererLease {
      if (!isCurrent()) return inactiveRendererLease(() => owner.view);
      attachment = owner.attachRenderer(isCurrent);
      return attachment;
    },
    cancel(reason: 'authority'): void {
      attachment?.cancel(reason);
    },
  });
}

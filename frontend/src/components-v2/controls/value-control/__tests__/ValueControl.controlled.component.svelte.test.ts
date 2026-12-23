import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { flushSync, mount, unmount } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import ValueControl from '../ValueControl.svelte';
import HBarRenderer from '../HBarRenderer.svelte';
import DiscreteRenderer from '../DiscreteRenderer.svelte';
import ExternalScalarRendererFixture from './ExternalScalarRendererFixture.svelte';
import { professionalSkin } from '../skins';
import type { Skin } from '../skin';
import { wheelControl } from '../wheel-control';
import {
  createBipolarContinuousScalarPolicy,
  createContinuousScalar,
  createDiscreteContinuousScalarPolicy,
  createHBarContinuousScalarPolicy,
  createKnobContinuousScalarPolicy,
  type CommandScalarFeedback,
  type ContinuousScalarBinding,
  type ContinuousScalarInput,
  type ContinuousScalarRendererSeat,
  type ContinuousScalarRendererLease,
} from '../../../../primitives/scalar/continuous-scalar.svelte';

const activationState = vi.hoisted(() => ({ selectedScalarAppearance: undefined as unknown }));

vi.mock('../../../../component-kits/activation', () => ({
  getSelectedScalarAppearance: () => activationState.selectedScalarAppearance,
}));

let components: ReturnType<typeof mount>[] = [];
let roots: HTMLElement[] = [];

function mountReactive(props: Record<string, unknown>) {
  const state = $state(props);
  const target = document.createElement('div');
  document.body.appendChild(target);
  roots.push(target);
  // The reactive prop object is the parent canonical source for this mounted witness.
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const component = mount(ValueControl as any, { target, props: state });
  components.push(component);
  flushSync();
  return { component, state, target };
}

function slider(target: HTMLElement): HTMLElement {
  return target.querySelector('[role="slider"]') as HTMLElement;
}

function visibleValue(target: HTMLElement): string | null {
  return target.querySelector('.vc-value')?.textContent ?? null;
}

function fill(target: HTMLElement): string | null {
  return target.querySelector('.vc-hbar')?.getAttribute('style') ?? null;
}

function pointer(target: HTMLElement, x: number) {
  const control = slider(target) as HTMLElement & { setPointerCapture?: (pointerId: number) => void };
  control.setPointerCapture = vi.fn();
  const event = new PointerEvent('pointerdown', { bubbles: true, clientX: x, pointerId: 1 });
  control.dispatchEvent(event);
}

beforeEach(() => {
  components = [];
  roots = [];
  activationState.selectedScalarAppearance = undefined;
});

afterEach(() => {
  components.forEach((component) => { void unmount(component); });
  roots.forEach((root) => root.remove());
});

const baseProps = {
  value: 20,
  min: 0,
  max: 100,
  step: 10,
  label: 'Controlled',
  renderer: 'hbar' as const,
  debounceMs: 0,
};

describe('deliberate wheel interaction', () => {
  it.each(['hbar', 'bipolar', 'discrete', 'knob', 'professional'])(
    'requires activation and preserves native slow steps for %s', (appearance) => {
      const onChange = vi.fn();
      const { target } = mountReactive({ ...baseProps, value: 50, step: 1,
        renderer: appearance === 'professional' ? 'knob' : appearance,
        skin: appearance === 'professional' ? professionalSkin : undefined, onChange });
      const control = slider(target);
      const wheel = (options: WheelEventInit = {}) => {
        const event = new WheelEvent('wheel', { deltaY: -1, bubbles: true, cancelable: true, ...options });
        control.dispatchEvent(event);
        flushSync();
        return event;
      };
      expect(wheel().defaultPrevented).toBe(false);
      expect(onChange).not.toHaveBeenCalled();
      control.focus();
      expect(wheel().defaultPrevented).toBe(false);
      control.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
      expect(control.dataset.wheelArmed).toBe('true');
      expect(wheel().defaultPrevented).toBe(true);
      expect(onChange).toHaveBeenCalledExactlyOnceWith(51);
      for (const options of [{ deltaY: 0 }, { deltaY: 0, deltaX: 12 }, { ctrlKey: true }, { metaKey: true }, { shiftKey: true }]) {
        expect(wheel(options).defaultPrevented).toBe(false);
      }
      expect(onChange).toHaveBeenCalledTimes(1);
      control.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      expect(control.dataset.wheelArmed).toBe('false');
      expect(wheel().defaultPrevented).toBe(false);
      for (const exit of ['blur', 'pointerleave']) {
        control.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
        expect(control.dataset.wheelArmed).toBe('true');
        control.dispatchEvent(new Event(exit));
        expect(control.dataset.wheelArmed).toBe('false');
        expect(wheel().defaultPrevented).toBe(false);
      }
      control.setPointerCapture = vi.fn();
      vi.spyOn(control.parentElement!, 'getBoundingClientRect')
        .mockReturnValue({ left: 0, width: 100 } as DOMRect);
      control.dispatchEvent(new PointerEvent('pointerdown', {
        button: 0, isPrimary: true, pointerId: 1, clientX: 50, bubbles: true,
      }));
      flushSync();
      expect(control.dataset.wheelArmed).toBe('true');
      expect(wheel().defaultPrevented).toBe(true);
    },
  );

  it('normalizes magnitude/time, caps bursts, resets on reversal and preserves scroll modifiers', () => {
    const node = document.createElement('div');
    node.tabIndex = 0;
    document.body.appendChild(node);
    roots.push(node);
    let view = { editable: true, interactionEpoch: 0 };
    const request = vi.fn();
    const lease = { get view() { return view; }, wheel: request };
    const action = wheelControl(node, { view, lease });
    const arm = () => node.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    const wheel = (time: number, deltaY: number, deltaMode = 0, extra: WheelEventInit = {}) => {
      const event = new WheelEvent('wheel', { deltaY, deltaMode, cancelable: true, ...extra });
      Object.defineProperty(event, 'timeStamp', { value: time });
      node.dispatchEvent(event);
      return event;
    };
    arm();
    wheel(1000, -120);
    wheel(1010, -120);
    wheel(1020, 120);
    wheel(1400, -3, 1);
    wheel(1410, -3, 1);
    wheel(1800, -0.15, 2);
    wheel(1810, -0.15, 2);
    expect(request.mock.calls.map(([event]) => event.steps)).toEqual([1, 8, 1, 1, 8, 1, 8]);
    request.mockClear();
    wheel(2200, -24);
    wheel(2208, -24);
    wheel(2600, -24);
    expect(request.mock.calls.map(([event]) => event.steps)).toEqual([1, 3, 1]);
    for (const extra of [{ deltaX: 30 }, { shiftKey: true }, { ctrlKey: true }, { metaKey: true }]) {
      expect(wheel(2700, -24, 0, extra).defaultPrevented).toBe(false);
    }
    expect(wheel(2700, 0).defaultPrevented).toBe(false);
    expect(wheel(2700, -1, 3).defaultPrevented).toBe(false);
    expect(request).toHaveBeenCalledTimes(3);
    view = { editable: true, interactionEpoch: 1 };
    expect(wheel(2800, -120).defaultPrevented).toBe(false);
    expect(node.dataset.wheelArmed).toBe('false');
    arm();
    view = { editable: false, interactionEpoch: 1 };
    action.update({ view, lease });
    expect(node.dataset.wheelArmed).toBe('false');
    expect(wheel(2900, -120).defaultPrevented).toBe(false);
    view = { editable: true, interactionEpoch: 2 };
    action.update({ view, lease });
    node.dispatchEvent(new PointerEvent('pointerdown', { button: 0, isPrimary: true }));
    expect(node.dataset.wheelArmed).toBe('true');
    // MOR-2522: arming must not paint an inline outline — an inline style
    // beats every stylesheet rule, so the 2px rectangle it drew could not be
    // restyled. The attribute plus the value-control.css illumination rule
    // are the whole arming treatment now.
    expect(node.style.outline).toBe('');
    expect(node.style.outlineOffset).toBe('');
    expect(wheel(3000, -120).defaultPrevented).toBe(true);
    window.dispatchEvent(new Event('blur'));
    expect(node.dataset.wheelArmed).toBe('false');
    action.destroy();
    expect(node.hasAttribute('data-wheel-armed')).toBe(false);
    expect(wheel(3010, -120).defaultPrevented).toBe(false);
    expect(request).toHaveBeenCalledTimes(4);
  });

  it.each(['hbar', 'bipolar', 'discrete', 'knob'])(
    '%s clamps accelerated input on its native lattice without delaying callbacks or canonical ARIA', (renderer) => {
      const onChange = vi.fn();
      const { target, state } = mountReactive({ ...baseProps,
        value: 3, min: -7, max: 13, step: 5, renderer, onChange });
      const control = slider(target);
      const arm = () => control.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
      const wheel = (time: number, deltaY: number) => {
        const event = new WheelEvent('wheel', { deltaY, bubbles: true, cancelable: true });
        Object.defineProperty(event, 'timeStamp', { value: time });
        control.dispatchEvent(event);
        flushSync();
        return event;
      };
      arm();
      wheel(1000, -120);
      expect(onChange).toHaveBeenLastCalledWith(8);
      wheel(1010, -120);
      expect(onChange).toHaveBeenLastCalledWith(13);
      expect(control.getAttribute('aria-valuenow')).toBe('3');
      wheel(1020, 120);
      wheel(1030, 120);
      expect(onChange).toHaveBeenLastCalledWith(-7);
      expect(onChange.mock.calls.every(([value]) => (value + 7) % 5 === 0)).toBe(true);
      state.disabled = true;
      flushSync();
      expect(control.dataset.wheelArmed).toBe('false');
      expect(wheel(1100, -120).defaultPrevented).toBe(false);
      state.disabled = false;
      flushSync();
      expect(wheel(1200, -120).defaultPrevented).toBe(false);
      arm();
      state.max = 18;
      flushSync();
      expect(control.dataset.wheelArmed).toBe('false');
      expect(wheel(1300, -120).defaultPrevented).toBe(false);
    },
  );
});

const commandFeedback = (
  over: Partial<CommandScalarFeedback> = {},
): Readonly<CommandScalarFeedback> => ({
  confirmed: 20,
  target: 30,
  requestedTarget: 30,
  phase: 'awaiting-confirmation',
  busy: true,
  availability: 'available',
  outcome: null,
  lifecycleId: 'life-1',
  transitionId: 'transition-1',
  sessionEpoch: 7,
  scope: { control: 'filter-width', receiver: 0 },
  repeatPolicy: 'latest-target-wins',
  ...over,
});

function commandBinding(
  request: (value: number) => void,
  over: Partial<CommandScalarFeedback> = {},
): ContinuousScalarBinding {
  const feedback = commandFeedback(over);
  const input = (): ContinuousScalarInput => ({
    evidence: 'command-feedback',
    command: 'set_filter_width',
    domain: { min: 0, max: 100, step: 10, defaultValue: 50, fineStepDivisor: 10 },
    enabled: true,
    request,
    feedback,
  });
  return createContinuousScalar(
    input,
    createHBarContinuousScalarPolicy({
      preview: 'confirmed', debounceMs: 0, describeTarget: (value) => `${value} Hz`,
    }),
  );
}

function countViewReads(
  binding: ContinuousScalarBinding,
  onRead: () => void,
): ContinuousScalarBinding {
  const countedLease = (lease: ContinuousScalarRendererLease): ContinuousScalarRendererLease => ({
    get view() { onRead(); return lease.view; },
    beginPointer: () => lease.beginPointer(),
    pointer: (token, candidate) => lease.pointer(token, candidate),
    endPointer: (token) => lease.endPointer(token),
    cancelPointer: (token) => lease.cancelPointer(token),
    nativeInput: (candidate) => lease.nativeInput(candidate),
    nativeChange: () => lease.nativeChange(),
    wheel: (event) => lease.wheel(event),
    key: (event) => lease.key(event),
    reset: () => lease.reset(),
    cancel: (reason) => lease.cancel(reason),
    dispose: () => lease.dispose(),
  });
  return {
    get view() { onRead(); return binding.view; },
    attachRenderer: (isCurrent) => countedLease(binding.attachRenderer(isCurrent)),
    cancel: (reason) => binding.cancel(reason),
    destroy: () => binding.destroy(),
  };
}

function readingBinding(value: number, request: (value: number) => void): ContinuousScalarBinding {
  return createContinuousScalar(
    () => ({
      evidence: 'reading',
      reading: { status: 'known', value },
      ownerKey: `external-${value}`,
      domain: { min: 0, max: 100, step: 10, defaultValue: 50, fineStepDivisor: 10 },
      enabled: true,
      request,
    }),
    createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 0 }),
  );
}

function bipolarBinding(value: number, request: (value: number) => void): ContinuousScalarBinding {
  return createContinuousScalar(
    () => ({
      evidence: 'reading',
      reading: { status: 'known', value },
      ownerKey: `external-bipolar-${value}`,
      domain: { min: -100, max: 100, step: 5, defaultValue: 0, fineStepDivisor: 10, keyboardStep: 50 },
      enabled: true,
      request,
    }),
    createBipolarContinuousScalarPolicy({ debounceMs: 0 }),
  );
}

function discreteBinding(value: number, request: (value: number) => void): ContinuousScalarBinding {
  return createContinuousScalar(
    () => ({
      evidence: 'reading',
      reading: { status: 'known', value },
      ownerKey: `external-discrete-${value}`,
      domain: { min: 0, max: 10, step: 1, defaultValue: null, fineStepDivisor: 10 },
      enabled: true,
      request,
    }),
    createDiscreteContinuousScalarPolicy({ debounceMs: 0 }),
  );
}

function knobCommandBinding(
  request: (value: number) => void,
  over: Partial<CommandScalarFeedback> = {},
): ContinuousScalarBinding {
  const feedback = commandFeedback(over);
  return createContinuousScalar(
    () => ({
      evidence: 'command-feedback',
      command: 'set_filter_width',
      domain: { min: 0, max: 100, step: 10, defaultValue: 50, fineStepDivisor: 10 },
      enabled: true,
      request,
      feedback,
    }),
    createKnobContinuousScalarPolicy({
      debounceMs: 0,
      describeTarget: (value) => `${value} Hz`,
    }),
  );
}

describe('ValueControl scalar accessibility presentation', () => {
  it.each(['hbar', 'bipolar', 'knob', 'discrete'] as const)(
    'places descriptive metadata on the actual %s slider and withdraws it without commands',
    (renderer) => {
      const onChange = vi.fn();
      const { state, target } = mountReactive({
        ...baseProps,
        renderer,
        accessibility: {
          description: 'Canonical receiver gain',
          valueText: '20 percent; device idle',
        },
        onChange,
      });
      const control = slider(target);

      expect(control.getAttribute('aria-valuetext')).toBe('20 percent; device idle');
      const descriptionId = control.getAttribute('aria-describedby');
      expect(descriptionId).not.toBeNull();
      expect(target.querySelector(`#${descriptionId}`)?.textContent)
        .toBe('Canonical receiver gain');
      expect(onChange).not.toHaveBeenCalled();

      state.accessibility = { description: null, valueText: null };
      flushSync();
      expect(control.getAttribute('aria-valuetext')).toBeNull();
      expect(control.getAttribute('aria-describedby')).toBeNull();
      expect(onChange).not.toHaveBeenCalled();
    },
  );

  it('updates host context without reading truth or replacing command feedback facts', () => {
    const request = vi.fn();
    const owner = commandBinding(request, {
      phase: 'failed',
      busy: false,
      outcome: { phase: 'failed', error: 'radio rejected' },
      transitionId: 'accessibility-failed',
    });
    let viewReads = 0;
    const binding = countViewReads(owner, () => { viewReads += 1; });
    const { state, target } = mountReactive({
      binding,
      label: 'Filter width',
      renderer: 'hbar',
      accessibility: {
        description: 'Canonical 20 Hz; device rejected the latest request',
        valueText: '20 Hz; failed request for 30 Hz',
      },
    });
    const readsAfterMount = viewReads;
    const control = slider(target);
    const descriptionText = () => target.querySelector(
      `#${control.getAttribute('aria-describedby')}`,
    )?.textContent;

    expect(descriptionText()).toBe('30 Hz. Canonical 20 Hz; device rejected the latest request');
    expect(control.getAttribute('aria-valuetext')).toBe('20 Hz; failed request for 30 Hz');
    expect(control.getAttribute('data-command-phase')).toBe('failed');
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('Failed: 30 Hz: radio rejected');
    expect(target.querySelectorAll('[data-control-feedback-status]')).toHaveLength(1);

    state.accessibility = {
      description: 'Canonical 20 Hz; retry available',
      valueText: '20 Hz; retry available',
    };
    flushSync();
    expect(descriptionText()).toBe('30 Hz. Canonical 20 Hz; retry available');
    expect(control.getAttribute('aria-valuetext')).toBe('20 Hz; retry available');
    expect(viewReads).toBe(readsAfterMount);
    expect(request).not.toHaveBeenCalled();

    state.accessibility = undefined;
    flushSync();
    expect(descriptionText()).toBe('30 Hz');
    expect(control.getAttribute('aria-valuetext')).toBeNull();
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('Failed: 30 Hz: radio rejected');
    expect(viewReads).toBe(readsAfterMount);
    expect(request).not.toHaveBeenCalled();
    owner.destroy();
  });
});

describe('ValueControl controlled HBar rendering', () => {
  it.each([
    ['built-in', undefined],
    ['selected custom HBar', { name: 'request-handoff-hbar', hbar: HBarRenderer }],
  ] as const)('hands an ended command-bound pointer request to truth through the %s route', (_route, skin) => {
    const request = vi.fn();
    const feedback = new SvelteMap([['value', commandFeedback({
      confirmed: 0.5,
      target: null,
      requestedTarget: null,
      phase: 'idle',
      busy: false,
      lifecycleId: null,
      transitionId: null,
      scope: { control: 'rf-gain', receiver: 0 },
    })]]);
    const binding = createContinuousScalar(
      () => ({
        evidence: 'command-feedback' as const,
        command: 'set_rf_gain',
        domain: { min: 0, max: 1, step: 0.01, defaultValue: 0, fineStepDivisor: 10 },
        enabled: true,
        request,
        feedback: feedback.get('value')!,
      }),
      createHBarContinuousScalarPolicy({ preview: 'optimistic', debounceMs: 50 }),
    );
    const { target } = mountReactive({
      binding, label: 'RF Gain', renderer: 'hbar', skin,
      displayFn: (value: number) => `${Math.round(value * 100)}%`,
    });
    const control = slider(target) as HTMLElement & {
      setPointerCapture: (id: number) => void;
      hasPointerCapture: (id: number) => boolean;
      releasePointerCapture: (id: number) => void;
    };
    control.setPointerCapture = vi.fn();
    control.hasPointerCapture = vi.fn(() => true);
    control.releasePointerCapture = vi.fn();
    vi.spyOn(target.querySelector('.vc-hbar') as HTMLElement, 'getBoundingClientRect')
      .mockReturnValue({ left: 0, width: 100 } as DOMRect);

    control.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true, clientX: 70, pointerId: 7,
    }));
    control.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 7 }));
    flushSync();
    expect(request).toHaveBeenCalledOnce();
    expect(Math.round(request.mock.calls[0][0] * 255)).toBe(179);
    expect(visibleValue(target)).toBe('70%');
    expect(fill(target)).toContain('--vc-fill-percent: 70');
    expect(control.getAttribute('aria-valuenow')).toBe('0.5');

    feedback.set('value', commandFeedback({
      confirmed: 0.5,
      target: 179 / 255,
      requestedTarget: 179 / 255,
      phase: 'awaiting-confirmation',
      busy: true,
      lifecycleId: 'rf-179',
      transitionId: 'rf-awaiting-179',
      scope: { control: 'rf-gain', receiver: 0 },
    }));
    flushSync();
    expect(visibleValue(target)).toBe('70%');
    expect(fill(target)).toContain('--vc-fill-percent: 70%');
    expect(control.getAttribute('aria-valuenow')).toBe('0.5');

    feedback.set('value', commandFeedback({
      confirmed: 179 / 255,
      target: null,
      requestedTarget: 179 / 255,
      phase: 'confirmed',
      busy: false,
      lifecycleId: 'rf-179',
      transitionId: 'rf-confirmed-179',
      outcome: { phase: 'confirmed' },
      scope: { control: 'rf-gain', receiver: 0 },
    }));
    flushSync();
    expect(visibleValue(target)).toBe('70%');
    expect(fill(target)).toContain(`--vc-fill-percent: ${(179 / 255) * 100}%`);
    expect(control.getAttribute('aria-valuenow')).toBe(String(179 / 255));

    feedback.set('value', commandFeedback({
      confirmed: 0.8,
      target: null,
      requestedTarget: null,
      phase: 'idle',
      busy: false,
      lifecycleId: null,
      transitionId: null,
      scope: { control: 'rf-gain', receiver: 0 },
    }));
    flushSync();
    expect(visibleValue(target)).toBe('80%');
    expect(fill(target)).toContain('--vc-fill-percent: 80%');
    expect(control.getAttribute('aria-valuenow')).toBe('0.8');
    binding.destroy();
  });

  it.each([
    ['built-in', undefined],
    ['selected custom HBar', { name: 'test-hbar', hbar: HBarRenderer }],
  ] as const)('forwards semantic value projection through the %s route', (_route, skin) => {
    const request = vi.fn();
    const binding = createContinuousScalar(
      () => ({
        evidence: 'reading' as const,
        reading: { status: 'known' as const, value: 2100 },
        ownerKey: 'nonuniform-width',
        domain: { min: 1800, max: 3000, step: 1, defaultValue: 1800, fineStepDivisor: 1 },
        enabled: true,
        request,
      }),
      createHBarContinuousScalarPolicy({ preview: 'confirmed', debounceMs: 0 }),
    );
    const valueProjection = {
      contextKey: 'USB:[1800,2100,3000]',
      positionOf: (value: number) => value === 2100 ? 0.5 : null,
      valueAt: (position: number) => position < 0.75 ? 2100 : 3000,
    };
    const { target } = mountReactive({
      binding, label: 'Projected width', renderer: 'hbar', skin,
      valueProjection, displayFn: (value: number) => `${value} Hz`,
    });

    expect(fill(target)).toContain('--vc-fill-percent: 50%');
    expect(slider(target).getAttribute('aria-valuenow')).toBe('2100');
    expect(slider(target).getAttribute('aria-valuetext')).toBe('2100 Hz');
    binding.destroy();
  });

  it.each([
    ['built-in', undefined],
    ['selected custom HBar', { name: 'status-hbar', hbar: HBarRenderer }],
  ] as const)('delivers one whole owner-issued status through the %s route', (_route, skin) => {
    const feedback = new SvelteMap([['value', commandFeedback({
      confirmed: 2100, target: null, requestedTarget: 2501, phase: 'failed', busy: false,
      outcome: { phase: 'failed', error: 'radio rejected' }, transitionId: 'width-failed',
    })]]);
    const owner = createContinuousScalar(
      () => ({
        evidence: 'command-feedback' as const,
        command: 'set_filter_width',
        domain: { min: 1800, max: 3000, step: 1, defaultValue: 1800, fineStepDivisor: 1 },
        enabled: true,
        request: vi.fn(),
        feedback: feedback.get('value')!,
      }),
      createHBarContinuousScalarPolicy({ preview: 'confirmed', debounceMs: 0 }),
    );
    let viewReads = 0;
    const binding = countViewReads(owner, () => { viewReads += 1; });
    const retained = $state({ text: null as string | null });
    let locale = 'en';
    const format = vi.fn(({ view }) =>
      `${locale}:${view.feedback.requestedTarget}/${view.feedback.confirmed}:radio rejected`);
    const accept = vi.fn((text: string | null) => { retained.text = text; });
    const issuedStatusPresentation = {
      get text() { return retained.text; }, format, accept,
    };
    const { state, target } = mountReactive({
      binding, label: 'Projected width', renderer: 'hbar', skin,
      valueProjection: {
        contextKey: 'USB:[1800,2100,3000]',
        positionOf: () => 0.5,
        valueAt: () => 2100,
      },
      issuedStatusPresentation,
    });

    expect(viewReads).toBe(1);
    expect(format).toHaveBeenCalledOnce();
    expect(accept).toHaveBeenCalledExactlyOnceWith('en:2501/2100:radio rejected');
    expect(target.querySelectorAll('[data-control-feedback-status]')).toHaveLength(1);
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('en:2501/2100:radio rejected');

    locale = 'ru';
    state.valueProjection = {
      contextKey: 'AM:[1800,2200,3000]',
      positionOf: () => 0.5,
      valueAt: () => 2200,
    };
    feedback.set('value', commandFeedback({
      confirmed: 2200, target: null, requestedTarget: 2501, phase: 'failed', busy: false,
      outcome: { phase: 'failed', error: 'radio rejected' }, transitionId: 'width-failed',
    }));
    flushSync();

    expect(viewReads).toBe(2);
    expect(format).toHaveBeenCalledOnce();
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('en:2501/2100:radio rejected');
    binding.destroy();
  });

  it('cancels deferred work and releases capture when projection context changes', () => {
    vi.useFakeTimers();
    const request = vi.fn();
    const binding = createContinuousScalar(
      () => ({
        evidence: 'reading' as const,
        reading: { status: 'known' as const, value: 20 },
        ownerKey: 'stable-owner',
        domain: { min: 0, max: 100, step: 10, defaultValue: 0, fineStepDivisor: 10 },
        enabled: true,
        request,
      }),
      createHBarContinuousScalarPolicy({ preview: 'confirmed', debounceMs: 50 }),
    );
    const projection = (contextKey: string) => ({
      contextKey,
      positionOf: (value: number) => value / 100,
      valueAt: (position: number) => position * 100,
    });
    const { state, target } = mountReactive({
      binding, label: 'Contextual', renderer: 'hbar', valueProjection: projection('USB:a'),
    });
    const control = slider(target) as HTMLElement & {
      setPointerCapture: (id: number) => void;
      hasPointerCapture: (id: number) => boolean;
      releasePointerCapture: (id: number) => void;
    };
    control.setPointerCapture = vi.fn();
    control.hasPointerCapture = vi.fn(() => true);
    control.releasePointerCapture = vi.fn();
    vi.spyOn(target.querySelector('.vc-hbar') as HTMLElement, 'getBoundingClientRect')
      .mockReturnValue({ left: 0, width: 100 } as DOMRect);

    control.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true, clientX: 40, pointerId: 7,
    }));
    expect(request).toHaveBeenCalledExactlyOnceWith(40);
    request.mockClear();
    state.valueProjection = projection('USB:b');
    flushSync();
    expect(control.releasePointerCapture).toHaveBeenCalledExactlyOnceWith(7);
    control.dispatchEvent(new PointerEvent('pointermove', {
      bubbles: true, clientX: 90, pointerId: 7,
    }));
    expect(request).not.toHaveBeenCalled();

    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    state.valueProjection = projection('AM:b');
    flushSync();
    vi.advanceTimersByTime(60);
    expect(request).not.toHaveBeenCalled();
    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    vi.advanceTimersByTime(60);
    expect(request).toHaveBeenCalledExactlyOnceWith(30);
    binding.destroy();
    vi.useRealTimers();
  });

  it('renders external command-owner feedback and domain without legacy decoration', () => {
    const pendingBinding = commandBinding(vi.fn());
    const failedBinding = commandBinding(vi.fn(), {
      phase: 'failed',
      busy: false,
      outcome: { phase: 'failed', error: 'radio rejected' },
      transitionId: 'transition-2',
    });
    const { state, target } = mountReactive({
      binding: pendingBinding,
      label: 'External command',
      renderer: 'hbar',
      feedbackPhase: 'legacy-phase',
      feedbackBusy: true,
      feedbackDescription: 'legacy description',
      feedbackStatus: 'legacy status',
    });
    const control = slider(target);

    expect(control.getAttribute('aria-valuemin')).toBe('0');
    expect(control.getAttribute('aria-valuemax')).toBe('100');
    expect(control.getAttribute('aria-valuenow')).toBe('20');
    expect(control.getAttribute('data-command-phase')).toBe('awaiting-confirmation');
    expect(control.getAttribute('aria-busy')).toBe('true');
    const descriptionId = control.getAttribute('aria-describedby');
    expect(target.querySelector(`#${descriptionId}`)?.textContent).toBe('30 Hz');
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('Awaiting confirmation: 30 Hz');
    expect(target.textContent).not.toContain('legacy description');
    expect(target.textContent).not.toContain('legacy status');

    state.binding = failedBinding;
    flushSync();
    const failedControl = slider(target);
    expect(failedControl).not.toBe(control);
    expect(failedControl.getAttribute('data-command-phase')).toBe('failed');
    expect(failedControl.getAttribute('aria-busy')).toBe('false');
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('Failed: 30 Hz: radio rejected');
    pendingBinding.destroy();
    failedBinding.destroy();
  });

  it('keeps invalid-domain known text while omitting geometry and numeric ARIA', () => {
    const { state, target } = mountReactive({
      ...baseProps,
      max: Number.NaN,
      displayFn: (value: number) => `KNOWN:${value}`,
      onChange: vi.fn(),
    });

    expect(visibleValue(target)).toBe('KNOWN:20');
    expect(fill(target)).toContain('--vc-fill-percent: 0%');
    expect(slider(target).getAttribute('aria-valuemin')).toBeNull();
    expect(slider(target).getAttribute('aria-valuemax')).toBeNull();
    expect(slider(target).getAttribute('aria-valuenow')).toBeNull();
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');

    state.max = 100;
    flushSync();
    expect(fill(target)).toContain('--vc-fill-percent: 20%');
    expect(slider(target).getAttribute('aria-valuenow')).toBe('20');
  });

  it('keeps feedback presentation inert by default on the actual slider', () => {
    const { target } = mountReactive({ ...baseProps, onChange: vi.fn() });
    const control = slider(target);

    expect(control.hasAttribute('data-command-phase')).toBe(false);
    expect(control.hasAttribute('aria-busy')).toBe(false);
    expect(control.hasAttribute('aria-describedby')).toBe(false);
    expect(target.querySelector('[data-control-feedback-status]')).toBeNull();
  });

  it.each([
    {
      label: 'Filter Width',
      description: 'Target 2400 Hz; last confirmed 2300 Hz',
      status: 'Awaiting confirmation: 2400 Hz',
    },
    {
      label: 'Notch Position',
      description: 'Цель 160; последнее подтверждённое 128',
      status: 'Ожидание подтверждения: 160',
    },
  ])('projects caller-authored feedback onto the $label HBar without changing truth', ({
    label, description, status,
  }) => {
    const onChange = vi.fn();
    const { target } = mountReactive({
      ...baseProps,
      label,
      optimistic: false,
      onChange,
      feedbackPhase: 'awaiting-confirmation',
      feedbackBusy: true,
      feedbackDescription: description,
      feedbackStatus: status,
    });
    const control = slider(target);
    const descriptionId = control.getAttribute('aria-describedby');

    expect(control.getAttribute('data-command-phase')).toBe('awaiting-confirmation');
    expect(control.getAttribute('aria-busy')).toBe('true');
    expect(descriptionId).toBeTruthy();
    expect(target.querySelector(`#${descriptionId}`)?.textContent).toBe(description);
    const live = target.querySelector('[data-control-feedback-status]');
    expect(live?.getAttribute('role')).toBe('status');
    expect(live?.getAttribute('aria-live')).toBe('polite');
    expect(live?.getAttribute('aria-atomic')).toBe('true');
    expect(live?.textContent).toBe(status);
    expect(visibleValue(target)).toContain('20');
    expect(fill(target)).toContain('--vc-fill-percent: 20%');
    expect(control.getAttribute('aria-valuenow')).toBe('20');

    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    flushSync();
    expect(onChange).toHaveBeenNthCalledWith(1, 30);
    expect(onChange).toHaveBeenNthCalledWith(2, 30);
    expect(control.getAttribute('aria-valuenow')).toBe('20');
    expect(fill(target)).toContain('--vc-fill-percent: 20%');
  });

  it.each(['confirmed', 'failed', 'timed-out', 'cancelled', 'superseded'])(
    'clears busy for terminal phase %s without changing canonical truth', (phase) => {
      const { state, target } = mountReactive({
        ...baseProps,
        optimistic: false,
        onChange: vi.fn(),
        feedbackPhase: 'awaiting-confirmation',
        feedbackBusy: true,
        feedbackDescription: 'Target 30; last confirmed 20',
        feedbackStatus: 'Awaiting confirmation: 30',
      });

      state.feedbackPhase = phase;
      state.feedbackBusy = false;
      state.feedbackDescription = null;
      state.feedbackStatus = `Terminal: ${phase}`;
      flushSync();

      const control = slider(target);
      expect(control.getAttribute('data-command-phase')).toBe(phase);
      expect(control.getAttribute('aria-busy')).toBe('false');
      expect(control.hasAttribute('aria-describedby')).toBe(false);
      expect(target.querySelector('[data-control-feedback-status]')?.textContent)
        .toBe(`Terminal: ${phase}`);
      expect(control.getAttribute('aria-valuenow')).toBe('20');
      expect(visibleValue(target)).toContain('20');
      expect(fill(target)).toContain('--vc-fill-percent: 20%');
    },
  );

  it('emits a controlled pointer target while display, fill, and ARIA remain canonical', () => {
    const onChange = vi.fn();
    const { target } = mountReactive({ ...baseProps, optimistic: false, onChange });
    vi.spyOn(target.querySelector('.vc-hbar') as HTMLElement, 'getBoundingClientRect')
      .mockReturnValue({ left: 0, width: 100 } as DOMRect);

    pointer(target, 80);
    flushSync();

    expect(onChange).toHaveBeenCalledWith(80);
    expect(visibleValue(target)).toContain('20');
    expect(fill(target)).toContain('--vc-fill-percent: 20%');
    expect(slider(target).getAttribute('aria-valuenow')).toBe('20');
  });

  it('makes a cancelled pointer token inert before a later move event', () => {
    const onChange = vi.fn();
    const { target } = mountReactive({ ...baseProps, onChange });
    vi.spyOn(target.querySelector('.vc-hbar') as HTMLElement, 'getBoundingClientRect')
      .mockReturnValue({ left: 0, width: 100 } as DOMRect);
    const control = slider(target) as HTMLElement & { setPointerCapture?: (pointerId: number) => void };
    control.setPointerCapture = vi.fn();

    control.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, clientX: 50, pointerId: 1 }));
    control.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, pointerId: 1 }));
    flushSync();
    expect(visibleValue(target)).toContain('20');
    expect(fill(target)).toContain('--vc-fill-percent: 20%');
    expect(control.getAttribute('aria-valuenow')).toBe('20');
    control.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, clientX: 80, pointerId: 1 }));

    expect(onChange.mock.calls).toEqual([[50]]);
  });

  it.each([
    [42, '42%', '42', '42%'],
    [Number.POSITIVE_INFINITY, '+INF', null, '0%'],
    [Number.NEGATIVE_INFINITY, '-INF', null, '0%'],
    [Number.NaN, 'NAN', null, '0%'],
  ] as const)('projects a %s reading synchronously through the caller formatter', (
    value, expectedText, expectedAria, expectedFill,
  ) => {
    const target = document.createElement('div');
    document.body.appendChild(target);
    roots.push(target);
    const component = mount(ValueControl, { target, props: {
      ...baseProps, value, max: 100, onChange: vi.fn(),
      displayFn: (candidate: number) => Number.isNaN(candidate) ? 'NAN'
        : candidate === Number.POSITIVE_INFINITY ? '+INF'
          : candidate === Number.NEGATIVE_INFINITY ? '-INF' : `${candidate}%`,
    } });
    components.push(component);

    expect(visibleValue(target)).toBe(expectedText);
    expect(slider(target).getAttribute('aria-valuenow')).toBe(expectedAria);
    expect(fill(target)).toContain(`--vc-fill-percent: ${expectedFill}`);
    expect(slider(target).getAttribute('aria-disabled')).toBe(Number.isFinite(value) ? 'false' : 'true');
  });

  it('replaces a nonfinite formatter without changing unknown numeric evidence', () => {
    const { state, target } = mountReactive({
      ...baseProps,
      value: Number.POSITIVE_INFINITY,
      displayFn: (value: number) => value === Number.POSITIVE_INFINITY ? 'POSITIVE' : 'other',
      onChange: vi.fn(),
    });

    expect(visibleValue(target)).toBe('POSITIVE');
    state.displayFn = (value: number) => value === Number.POSITIVE_INFINITY ? '+INF' : 'other';
    flushSync();

    expect(visibleValue(target)).toBe('+INF');
    expect(slider(target).getAttribute('aria-valuenow')).toBeNull();
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
    expect(fill(target)).toContain('--vc-fill-percent: 0%');
  });

  it('replaces raw and external modes while preserving caller-owned lifetime', async () => {
    const rawRequest = vi.fn();
    const externalRequest = vi.fn();
    const external = readingBinding(70, externalRequest);
    const { component, state, target } = mountReactive({ ...baseProps, onChange: rawRequest });
    const rawSlider = slider(target);

    state.binding = external;
    flushSync();
    expect(visibleValue(target)).toContain('70');
    rawSlider.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(rawRequest).not.toHaveBeenCalled();

    state.binding = undefined;
    state.value = 40;
    flushSync();
    expect(visibleValue(target)).toContain('40');
    const externalLease = external.attachRenderer();
    expect(externalLease.key({ key: 'ArrowRight', fine: false })).toBe(true);
    expect(externalRequest).toHaveBeenCalledWith(80);
    externalLease.dispose();

    components = components.filter((candidate) => candidate !== component);
    await unmount(component);
    const retainedLease = external.attachRenderer();
    expect(retainedLease.beginPointer()).not.toBeNull();
    retainedLease.dispose();
    external.destroy();
  });

  it('detaches a replaced external binding and renders its successor synchronously', () => {
    const firstRequest = vi.fn();
    const secondRequest = vi.fn();
    const first = readingBinding(20, firstRequest);
    const second = readingBinding(80, secondRequest);
    const { state, target } = mountReactive({ binding: first, label: 'Bound', renderer: 'hbar' });
    const retainedSlider = slider(target);

    state.binding = second;
    flushSync();
    expect(visibleValue(target)).toContain('80');
    retainedSlider.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(firstRequest).not.toHaveBeenCalled();
    expect(secondRequest).not.toHaveBeenCalled();
    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(secondRequest).toHaveBeenCalledWith(90);

    const firstLease = first.attachRenderer();
    expect(firstLease.beginPointer()).not.toBeNull();
    firstLease.dispose();
    first.destroy();
    second.destroy();
  });

  it('uses canonical value for controlled keyboard arithmetic until the parent accepts', () => {
    const onChange = vi.fn();
    const { target } = mountReactive({ ...baseProps, optimistic: false, onChange });

    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    flushSync();

    expect(onChange).toHaveBeenNthCalledWith(1, 30);
    expect(onChange).toHaveBeenNthCalledWith(2, 30);
    expect(visibleValue(target)).toContain('20');
  });

  it('keeps a same-value parent update authoritative after a rejected controlled request', () => {
    const onChange = vi.fn();
    const { state, target } = mountReactive({ ...baseProps, optimistic: false, onChange });

    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    state.value = 20;
    flushSync();

    expect(onChange).toHaveBeenCalledWith(30);
    expect(visibleValue(target)).toContain('20');
    expect(fill(target)).toContain('--vc-fill-percent: 20%');
  });

  it('adopts an accepted parent value immediately and uses it for the next keyboard step', () => {
    const onChange = vi.fn();
    const { state, target } = mountReactive({ ...baseProps, optimistic: false, onChange });

    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    state.value = 30;
    flushSync();

    expect(visibleValue(target)).toContain('30');
    expect(fill(target)).toContain('--vc-fill-percent: 30%');
    expect(slider(target).getAttribute('aria-valuenow')).toBe('30');
    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(onChange).toHaveBeenLastCalledWith(40);
  });

  it('preserves immediate optimistic HBar rendering by default', () => {
    const onChange = vi.fn();
    const { target } = mountReactive({ ...baseProps, onChange });

    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    flushSync();

    expect(onChange).toHaveBeenCalledWith(30);
    expect(visibleValue(target)).toContain('30');
    expect(fill(target)).toContain('--vc-fill-percent: 30%');
  });

  it('revokes a live disabled HBar binding even when a key event is forced through', () => {
    const onChange = vi.fn();
    const { state, target } = mountReactive({ ...baseProps, onChange });
    state.disabled = true;
    flushSync();

    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));

    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
    expect(onChange).not.toHaveBeenCalled();
  });
});

describe('ValueControl controlled Bipolar rendering', () => {
  it('cancels a Bipolar pointer draft and makes its retained move inert', () => {
    const onChange = vi.fn();
    const { target } = mountReactive({
      value: 0,
      min: -100,
      max: 100,
      step: 5,
      label: 'Pointer',
      renderer: 'bipolar',
      debounceMs: 0,
      onChange,
    });
    const control = slider(target) as HTMLElement & {
      setPointerCapture?: (pointerId: number) => void;
      releasePointerCapture?: (pointerId: number) => void;
    };
    control.setPointerCapture = vi.fn();
    control.releasePointerCapture = vi.fn();
    vi.spyOn(target.querySelector('.vc-bipolar') as HTMLElement, 'getBoundingClientRect')
      .mockReturnValue({ left: 0, width: 100 } as DOMRect);

    control.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true, clientX: 75, pointerId: 1,
    }));
    control.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, pointerId: 1 }));
    control.dispatchEvent(new PointerEvent('pointermove', {
      bubbles: true, clientX: 100, pointerId: 1,
    }));
    flushSync();

    expect(onChange.mock.calls).toEqual([[50]]);
    expect(visibleValue(target)).toBe('0');
  });

  it('reconciles a rejected raw wheel draft when the shared wheel lease expires', () => {
    vi.useFakeTimers();
    const onChange = vi.fn();
    const { target } = mountReactive({
      value: 0,
      min: -100,
      max: 100,
      step: 5,
      label: 'Rejected',
      renderer: 'bipolar',
      debounceMs: 0,
      onChange,
    });
    const control = slider(target);

    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    control.dispatchEvent(new WheelEvent('wheel', { deltaY: -1, bubbles: true, cancelable: true }));
    flushSync();
    expect(onChange).toHaveBeenCalledExactlyOnceWith(5);
    expect(visibleValue(target)).toBe('+5');

    vi.advanceTimersByTime(300);
    flushSync();
    expect(visibleValue(target)).toBe('0');
    expect(control.getAttribute('aria-valuenow')).toBe('0');
    vi.useRealTimers();
  });

  it('replaces HBar with Bipolar on the same external owner and revokes retained callbacks', () => {
    const request = vi.fn();
    const binding = bipolarBinding(0, request);
    const { state, target } = mountReactive({ binding, label: 'Replaceable', renderer: 'hbar' });
    const retainedHBar = slider(target);

    state.renderer = 'bipolar';
    flushSync();
    expect(target.querySelector('.vc-bipolar')).not.toBeNull();
    expect(visibleValue(target)).toBe('0');

    retainedHBar.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).not.toHaveBeenCalled();
    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).toHaveBeenCalledExactlyOnceWith(50);

    const retainedLease = binding.attachRenderer();
    expect(retainedLease.beginPointer()).not.toBeNull();
    retainedLease.dispose();
    binding.destroy();
  });

  it('replaces HBar with Knob on the same external owner and revokes retained callbacks', () => {
    const request = vi.fn();
    const binding = readingBinding(20, request);
    const { state, target } = mountReactive({ binding, label: 'Replaceable', renderer: 'hbar' });
    const retainedHBar = slider(target);

    state.renderer = 'knob';
    flushSync();
    expect(target.querySelector('.vc-knob')).not.toBeNull();
    expect(slider(target).getAttribute('aria-valuenow')).toBe('20');

    retainedHBar.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).not.toHaveBeenCalled();
    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).toHaveBeenCalledExactlyOnceWith(30);

    const retainedLease = binding.attachRenderer();
    expect(retainedLease.beginPointer()).not.toBeNull();
    retainedLease.dispose();
    binding.destroy();
  });

  it('preserves command feedback and announcement identity across Bipolar appearance replacement', () => {
    const binding = commandBinding(vi.fn(), {
      phase: 'failed',
      busy: false,
      outcome: { phase: 'failed', error: 'radio rejected' },
      transitionId: 'failed-bipolar',
    });
    const { state, target } = mountReactive({ binding, label: 'Feedback', renderer: 'hbar' });
    const first = slider(target);
    expect(first.getAttribute('data-command-phase')).toBe('failed');
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('Failed: 30 Hz: radio rejected');

    state.renderer = 'bipolar';
    flushSync();
    const replacement = slider(target);
    expect(replacement.getAttribute('data-command-phase')).toBe('failed');
    expect(replacement.getAttribute('aria-busy')).toBe('false');
    const descriptionId = replacement.getAttribute('aria-describedby');
    expect(target.querySelector(`#${descriptionId}`)?.textContent).toBe('30 Hz');
    expect(target.querySelector('[data-control-feedback-status]')).toBeNull();
    binding.destroy();
  });

  it.each([
    [Number.POSITIVE_INFINITY, '+INF'],
    [Number.NEGATIVE_INFINITY, '-INF'],
    [Number.NaN, 'NAN'],
  ] as const)('keeps exact legacy formatting for nonfinite Bipolar input %s', (value, expected) => {
    const { target } = mountReactive({
      value,
      min: -100,
      max: 100,
      step: 5,
      label: 'Nonfinite',
      renderer: 'bipolar',
      onChange: vi.fn(),
      displayFn: (candidate: number) => Number.isNaN(candidate) ? 'NAN'
        : candidate === Number.POSITIVE_INFINITY ? '+INF' : '-INF',
    });

    expect(visibleValue(target)).toBe(expected);
    expect(slider(target).getAttribute('aria-valuenow')).toBeNull();
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
  });

  it('distinguishes a known invalid-domain Bipolar reading from an unknown reading', () => {
    const { state, target } = mountReactive({
      value: 25,
      min: -100,
      max: Number.NaN,
      step: 5,
      label: 'Domain',
      renderer: 'bipolar',
      onChange: vi.fn(),
      displayFn: (candidate: number) => Number.isNaN(candidate) ? 'UNKNOWN' : `KNOWN:${candidate}`,
    });

    expect(visibleValue(target)).toBe('KNOWN:25');
    expect(slider(target).getAttribute('aria-valuenow')).toBeNull();
    state.value = Number.NaN;
    flushSync();
    expect(visibleValue(target)).toBe('UNKNOWN');
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
  });
});

describe('ValueControl controlled Discrete rendering', () => {
  it('keeps a raw unknown reading undimmed but noninteractive without numeric value ARIA', () => {
    const onChange = vi.fn();
    const { target } = mountReactive({
      value: Number.NaN,
      min: 0,
      max: 100,
      step: 10,
      disabled: false,
      label: 'Unknown raw Discrete',
      renderer: 'discrete',
      onChange,
    });
    const wrapper = target.querySelector('.vc-discrete')!;
    const control = slider(target);

    expect(wrapper.classList.contains('dimmed')).toBe(false);
    expect(wrapper.classList.contains('disabled')).toBe(false);
    expect(wrapper.classList.contains('interaction-disabled')).toBe(true);
    expect(control.getAttribute('aria-valuenow')).toBeNull();
    expect(control.getAttribute('aria-disabled')).toBe('true');
    expect(control.getAttribute('tabindex')).toBe('-1');
    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    control.dispatchEvent(new WheelEvent('wheel', { deltaY: -1, bubbles: true }));
    expect(onChange).not.toHaveBeenCalled();
  });

  it('dims an explicitly disabled raw Discrete without changing owner editability', () => {
    const { target } = mountReactive({
      value: 20,
      min: 0,
      max: 100,
      step: 10,
      disabled: true,
      label: 'Disabled raw Discrete',
      renderer: 'discrete',
      onChange: vi.fn(),
    });

    expect(target.querySelector('.vc-discrete')?.classList.contains('dimmed')).toBe(true);
    expect(target.querySelector('.vc-discrete')?.classList.contains('interaction-disabled')).toBe(true);
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
    expect(slider(target).getAttribute('tabindex')).toBe('-1');
  });

  it('retains default noneditable dimming for a direct external binding', () => {
    const binding = createContinuousScalar(
      () => ({
        evidence: 'reading',
        reading: { status: 'unknown' },
        ownerKey: 'external-unknown-discrete',
        domain: { min: 0, max: 100, step: 10, defaultValue: null, fineStepDivisor: 10 },
        enabled: true,
        request: vi.fn(),
      }),
      createDiscreteContinuousScalarPolicy({ debounceMs: 0 }),
    );
    const { target } = mountReactive({
      binding,
      label: 'External unknown Discrete',
      renderer: 'discrete',
    });

    expect(target.querySelector('.vc-discrete')?.classList.contains('dimmed')).toBe(true);
    expect(target.querySelector('.vc-discrete')?.classList.contains('interaction-disabled')).toBe(true);
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
    binding.destroy();
  });

  it('keeps pending owner work intact when direct renderer dimming changes', () => {
    vi.useFakeTimers();
    const request = vi.fn();
    const binding = createContinuousScalar(
      () => ({
        evidence: 'reading',
        reading: { status: 'known', value: 20 },
        ownerKey: 'direct-cosmetic-discrete',
        domain: { min: 0, max: 100, step: 10, defaultValue: null, fineStepDivisor: 10 },
        enabled: true,
        request,
      }),
      createDiscreteContinuousScalarPolicy({ debounceMs: 50 }),
    );
    const state = $state({
      binding,
      label: 'Direct cosmetic Discrete',
      dimmed: false,
    });
    const target = document.createElement('div');
    document.body.appendChild(target);
    roots.push(target);
    const component = mount(DiscreteRenderer, { target, props: state });
    components.push(component);
    flushSync();

    try {
      slider(target).dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
      );
      state.dimmed = true;
      flushSync();
      expect(target.querySelector('.vc-discrete')?.classList.contains('dimmed')).toBe(true);
      expect(target.querySelector('.vc-discrete')?.classList.contains('interaction-disabled')).toBe(false);
      expect(slider(target).getAttribute('aria-disabled')).toBe('false');
      expect(slider(target).getAttribute('tabindex')).toBe('0');
      expect(visibleValue(target)).toBe('30');

      vi.advanceTimersByTime(50);
      expect(request).toHaveBeenCalledExactlyOnceWith(30);
    } finally {
      binding.destroy();
      vi.useRealTimers();
    }
  });

  it.each([
    ['optimistic', false],
    ['keyboardStep', 5],
  ] as const)('keeps a pending Discrete request when ignored raw %s changes', (prop, next) => {
    vi.useFakeTimers();
    try {
      const onChange = vi.fn();
      const { state, target } = mountReactive({
        value: 20,
        min: 0,
        max: 100,
        step: 10,
        keyboardStep: 40,
        optimistic: true,
        label: 'Ignored authority input',
        renderer: 'discrete',
        debounceMs: 50,
        onChange,
      });

      slider(target).dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
      );
      state[prop] = next;
      flushSync();
      vi.advanceTimersByTime(50);

      expect(onChange).toHaveBeenCalledExactlyOnceWith(30);
    } finally {
      vi.useRealTimers();
    }
  });

  it('cancels a Discrete pointer draft and reconciles rejected wheel state at expiry', () => {
    vi.useFakeTimers();
    const onChange = vi.fn();
    const { target } = mountReactive({
      value: 4,
      min: 0,
      max: 10,
      step: 1,
      label: 'Discrete lifecycle',
      renderer: 'discrete',
      debounceMs: 0,
      onChange,
    });
    const control = slider(target) as HTMLElement & {
      setPointerCapture?: (pointerId: number) => void;
      releasePointerCapture?: (pointerId: number) => void;
    };
    control.setPointerCapture = vi.fn();
    control.releasePointerCapture = vi.fn();
    vi.spyOn(target.querySelector('.vc-discrete') as HTMLElement, 'getBoundingClientRect')
      .mockReturnValue({ left: 0, width: 100 } as DOMRect);

    control.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true, clientX: 80, pointerId: 1,
    }));
    control.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, pointerId: 1 }));
    control.dispatchEvent(new PointerEvent('pointermove', {
      bubbles: true, clientX: 100, pointerId: 1,
    }));
    flushSync();
    expect(onChange.mock.calls).toEqual([[8]]);
    expect(visibleValue(target)).toBe('4');

    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    control.dispatchEvent(new WheelEvent('wheel', { deltaY: -1, bubbles: true, cancelable: true }));
    flushSync();
    expect(onChange).toHaveBeenLastCalledWith(5);
    expect(visibleValue(target)).toBe('5');
    vi.advanceTimersByTime(300);
    flushSync();
    expect(visibleValue(target)).toBe('4');
    vi.useRealTimers();
  });

  it('replaces HBar with Discrete on the same external owner and revokes retained callbacks', () => {
    const request = vi.fn();
    const binding = discreteBinding(4, request);
    const { state, target } = mountReactive({ binding, label: 'Replaceable', renderer: 'hbar' });
    const retainedHBar = slider(target);

    state.renderer = 'discrete';
    flushSync();
    expect(target.querySelector('.vc-discrete')).not.toBeNull();
    expect(visibleValue(target)).toBe('4');

    retainedHBar.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).not.toHaveBeenCalled();
    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).toHaveBeenCalledExactlyOnceWith(5);

    const retainedLease = binding.attachRenderer();
    expect(retainedLease.beginPointer()).not.toBeNull();
    retainedLease.dispose();
    binding.destroy();
  });

  it.each([
    ['built-in', undefined],
    ['selected custom Discrete', { name: 'persistent-status-discrete', discrete: DiscreteRenderer }],
  ] as const)('preserves current feedback without replaying old live status in %s', (_route, skin) => {
    const request = vi.fn();
    const owner = commandBinding(request, {
      phase: 'failed',
      busy: false,
      outcome: { phase: 'failed', error: 'radio rejected' },
      transitionId: 'failed-discrete',
    });
    let viewReads = 0;
    const binding = countViewReads(owner, () => { viewReads += 1; });
    const { state, target } = mountReactive({
      binding, label: 'Feedback', renderer: 'hbar', skin,
    });
    expect(viewReads).toBe(1);
    const retainedHBar = slider(target);
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('Failed: 30 Hz: radio rejected');

    state.renderer = 'discrete';
    flushSync();
    const replacement = slider(target);
    expect(viewReads).toBe(3);
    expect(replacement.getAttribute('data-command-phase')).toBe('failed');
    expect(replacement.getAttribute('aria-busy')).toBe('false');
    const describedIds = replacement.getAttribute('aria-describedby')?.split(' ') ?? [];
    expect(describedIds).toHaveLength(2);
    expect(describedIds.map((id) => target.querySelector(`#${id}`)?.textContent))
      .toEqual(['30 Hz', 'Failed: 30 Hz: radio rejected']);
    const currentStatus = target.querySelector('[data-control-feedback-current-status]');
    expect(currentStatus?.getAttribute('role')).toBeNull();
    expect(currentStatus?.getAttribute('aria-live')).toBeNull();
    expect(target.querySelector('[data-control-feedback-status]')).toBeNull();

    retainedHBar.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).not.toHaveBeenCalled();
    replacement.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).toHaveBeenCalledExactlyOnceWith(30);
    owner.destroy();
  });

  it.each([
    [Number.POSITIVE_INFINITY, '+INF'],
    [Number.NEGATIVE_INFINITY, '-INF'],
    [Number.NaN, 'NAN'],
  ] as const)('keeps exact legacy formatting for nonfinite Discrete input %s', (value, expected) => {
    const { target } = mountReactive({
      value,
      min: 0,
      max: 10,
      step: 1,
      label: 'Nonfinite',
      renderer: 'discrete',
      onChange: vi.fn(),
      displayFn: (candidate: number) => Number.isNaN(candidate) ? 'NAN'
        : candidate === Number.POSITIVE_INFINITY ? '+INF' : '-INF',
    });

    expect(visibleValue(target)).toBe(expected);
    expect(slider(target).getAttribute('aria-valuenow')).toBeNull();
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
  });

  it('distinguishes known invalid-domain Discrete evidence from an unknown reading', () => {
    const { state, target } = mountReactive({
      value: 4,
      min: 0,
      max: Number.NaN,
      step: 1,
      label: 'Domain',
      renderer: 'discrete',
      onChange: vi.fn(),
      displayFn: (candidate: number) => Number.isNaN(candidate) ? 'UNKNOWN' : `KNOWN:${candidate}`,
    });

    expect(visibleValue(target)).toBe('KNOWN:4');
    expect(slider(target).getAttribute('aria-valuenow')).toBeNull();
    state.value = Number.NaN;
    flushSync();
    expect(visibleValue(target)).toBe('UNKNOWN');
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
  });
});

describe('ValueControl controlled Knob skins', () => {
  it.each([
    ['standard', undefined],
    ['professional', professionalSkin],
  ] as const)('preserves relative coarse and Shift-fine pointer geometry in %s', (_name, skin) => {
    const onChange = vi.fn();
    const { target } = mountReactive({
      value: 50,
      min: 0,
      max: 100,
      step: 10,
      fineStepDivisor: 10,
      label: 'Relative pointer',
      renderer: 'knob',
      skin,
      onChange,
    });
    const control = slider(target) as HTMLElement & {
      setPointerCapture?: (pointerId: number) => void;
      releasePointerCapture?: (pointerId: number) => void;
    };
    control.setPointerCapture = vi.fn();
    control.releasePointerCapture = vi.fn();

    control.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true, clientY: 100, pointerId: 1,
    }));
    control.dispatchEvent(new PointerEvent('pointermove', {
      bubbles: true, clientY: 99, pointerId: 1,
    }));
    control.dispatchEvent(new PointerEvent('pointermove', {
      bubbles: true, clientY: 88, pointerId: 1, shiftKey: true,
    }));

    expect(onChange.mock.calls).toEqual([[70], [51]]);
  });

  it('keeps equivalent wheel traces across appearance and token changes', () => {
    const onChange = vi.fn();
    const { state, target } = mountReactive({
      value: 50,
      min: 0,
      max: 100,
      step: 10,
      label: 'Appearance-only',
      renderer: 'knob',
      onChange,
    });

    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    slider(target).dispatchEvent(new WheelEvent('wheel', {
      deltaY: -1, bubbles: true, cancelable: true,
    }));
    state.skin = professionalSkin;
    state.arcAngle = 180;
    state.tickCount = 5;
    state.accentColor = '#ff0000';
    flushSync();
    slider(target).dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    slider(target).dispatchEvent(new WheelEvent('wheel', {
      deltaY: -1, bubbles: true, cancelable: true,
    }));

    expect(onChange.mock.calls).toEqual([[60], [60]]);
  });

  it.each([
    ['standard', undefined],
    ['professional', professionalSkin],
  ] as const)('shows pending command feedback in %s', (_name, skin) => {
    const binding = knobCommandBinding(vi.fn(), {
      phase: 'awaiting-confirmation',
      busy: true,
      transitionId: 'pending-knob',
    });
    const { target } = mountReactive({
      binding,
      label: 'Pending knob',
      renderer: 'knob',
      skin,
    });
    const control = slider(target);

    expect(control.getAttribute('data-command-phase')).toBe('awaiting-confirmation');
    expect(control.getAttribute('aria-busy')).toBe('true');
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('Awaiting confirmation: 30 Hz');
    binding.destroy();
  });

  it.each([
    ['standard', undefined],
    ['professional', professionalSkin],
  ] as const)('preserves unavailable command evidence in %s', (_name, skin) => {
    const binding = knobCommandBinding(vi.fn(), {
      confirmed: null,
      target: null,
      requestedTarget: null,
      phase: 'unavailable',
      busy: false,
      availability: 'unavailable',
    });
    const { target } = mountReactive({
      binding,
      label: 'Unavailable knob',
      renderer: 'knob',
      skin,
    });

    expect(slider(target).getAttribute('aria-valuenow')).toBeNull();
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
    binding.destroy();
  });

  it('replaces Standard with Professional while preserving feedback and revoking the old lease', () => {
    const request = vi.fn();
    const binding = knobCommandBinding(request, {
      phase: 'failed',
      busy: false,
      outcome: { phase: 'failed', error: 'radio rejected' },
      transitionId: 'failed-knob',
    });
    const { state, target } = mountReactive({
      binding,
      label: 'Skinned command',
      renderer: 'knob',
    });
    const standard = slider(target);

    expect(target.querySelector('.vc-knob')).not.toBeNull();
    expect(standard.getAttribute('aria-valuenow')).toBe('20');
    expect(standard.getAttribute('data-command-phase')).toBe('failed');
    expect(target.querySelector('[data-control-feedback-status]')?.textContent)
      .toBe('Failed: 30 Hz: radio rejected');

    state.skin = professionalSkin;
    flushSync();
    const professional = slider(target);
    expect(target.querySelector('.pro-knob')).not.toBeNull();
    expect(professional.getAttribute('aria-valuenow')).toBe('20');
    expect(professional.getAttribute('data-command-phase')).toBe('failed');
    expect(professional.getAttribute('aria-busy')).toBe('false');
    const descriptionId = professional.getAttribute('aria-describedby');
    expect(target.querySelector(`#${descriptionId}`)?.textContent).toBe('30 Hz');
    expect(target.querySelector('[data-control-feedback-status]')).toBeNull();

    standard.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).not.toHaveBeenCalled();
    professional.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request).toHaveBeenCalledExactlyOnceWith(30);
    binding.destroy();
  });

  it.each([
    [Number.POSITIVE_INFINITY, '+INF'],
    [Number.NEGATIVE_INFINITY, '-INF'],
    [Number.NaN, 'NAN'],
  ] as const)('keeps exact raw Knob formatting for nonfinite input %s', (value, expected) => {
    const { target } = mountReactive({
      value,
      min: 0,
      max: 100,
      step: 10,
      label: 'Nonfinite Knob',
      renderer: 'knob',
      onChange: vi.fn(),
      displayFn: (candidate: number) => Number.isNaN(candidate) ? 'NAN'
        : candidate === Number.POSITIVE_INFINITY ? '+INF' : '-INF',
    });

    expect(target.querySelector('.vc-knob-value')?.textContent).toBe(expected);
    expect(slider(target).getAttribute('aria-valuenow')).toBeNull();
    expect(slider(target).getAttribute('aria-disabled')).toBe('true');
  });
});

describe('ValueControl external scalar appearances', () => {
  const fixtureComponent = ExternalScalarRendererFixture as unknown as NonNullable<Skin['hbar']>;
  const externalAppearance = {
    name: 'External fixture',
    knob: fixtureComponent as unknown as NonNullable<Skin['knob']>,
    hbar: fixtureComponent,
    bipolar: fixtureComponent as unknown as NonNullable<Skin['bipolar']>,
    discrete: fixtureComponent as unknown as NonNullable<Skin['discrete']>,
  } satisfies Skin;

  it.each([
    ['hbar', {
      valueProjection: {
        contextKey: 'USB:[1800,2100,3000]',
        positionOf: () => 0.5,
        valueAt: () => 20,
      },
      issuedStatusPresentation: { text: 'issued', format: () => 'issued', accept: vi.fn() },
    }],
    ['bipolar', {}],
    ['knob', { arcAngle: 180, tickCount: 5, tickLabels: ['A', 'B'] }],
    ['discrete', {
      tickLabels: ['Low', 'High'], showAllTicks: false, tickStyle: 'led', disabled: true,
    }],
  ] as const)('renders the selected external %s member with the complete host prop set', (
    renderer, extra,
  ) => {
    activationState.selectedScalarAppearance = externalAppearance;
    const { target } = mountReactive({
      ...baseProps,
      ...extra,
      renderer,
      displayFn: (candidate: number) => `display:${candidate}`,
      accentColor: '#123456',
      fillColor: '#234567',
      fillGradient: ['#345678', '#456789'],
      trackColor: '#56789a',
      showValue: false,
      showLabel: false,
      compact: true,
      variant: 'hardware-illuminated',
      unit: 'dB',
      shortcutHint: 'Alt+S',
      title: 'Scalar title',
      accessibility: {
        description: 'Canonical scalar control',
        valueText: '20 units; device idle',
      },
      feedbackPhase: 'failed',
      feedbackBusy: false,
      feedbackDescription: 'Legacy description',
      feedbackStatus: 'Legacy status',
      onChange: vi.fn(),
    });
    const control = slider(target);
    const externalControl = control as HTMLElement & {
      readonly rendererSeat: ContinuousScalarRendererSeat;
    };

    expect(control.getAttribute('data-external-scalar-renderer')).toBe(renderer);
    expect('destroy' in externalControl.rendererSeat).toBe(false);
    expect(typeof externalControl.rendererSeat.attachRenderer).toBe('function');
    expect(typeof externalControl.rendererSeat.cancel).toBe('function');
    expect(control.getAttribute('data-label')).toBe('Controlled');
    expect(control.getAttribute('data-display')).toBe('display:20');
    expect(control.getAttribute('data-accent-color')).toBe('#123456');
    expect(control.getAttribute('data-fill-color')).toBe('#234567');
    expect(control.getAttribute('data-fill-gradient')).toBe('#345678|#456789');
    expect(control.getAttribute('data-track-color')).toBe('#56789a');
    expect(control.getAttribute('data-show-value')).toBe('false');
    expect(control.getAttribute('data-show-label')).toBe('false');
    expect(control.getAttribute('data-compact')).toBe('true');
    expect(control.getAttribute('data-variant')).toBe('hardware-illuminated');
    expect(control.getAttribute('data-unit')).toBe('dB');
    expect(control.getAttribute('data-shortcut-hint')).toBe('Alt+S');
    expect(control.getAttribute('data-title')).toBe('Scalar title');
    expect(control.getAttribute('data-accessibility-description')).toBe('Canonical scalar control');
    expect(control.getAttribute('data-accessibility-value-text')).toBe('20 units; device idle');
    expect(control.getAttribute('data-legacy-phase')).toBe('failed');
    expect(control.getAttribute('data-legacy-busy')).toBe('false');
    expect(control.getAttribute('data-legacy-description')).toBe('Legacy description');
    expect(control.getAttribute('data-legacy-status')).toBe('Legacy status');
    if (renderer === 'hbar') {
      expect(control.getAttribute('data-projection-context')).toBe('USB:[1800,2100,3000]');
      expect(control.getAttribute('data-issued-status')).toBe('issued');
    } else if (renderer === 'knob') {
      expect(control.getAttribute('data-arc-angle')).toBe('180');
      expect(control.getAttribute('data-tick-count')).toBe('5');
      expect(control.getAttribute('data-tick-labels')).toBe('A|B');
    } else if (renderer === 'discrete') {
      expect(control.getAttribute('data-tick-labels')).toBe('Low|High');
      expect(control.getAttribute('data-show-all-ticks')).toBe('false');
      expect(control.getAttribute('data-tick-style')).toBe('led');
      expect(control.getAttribute('data-dimmed')).toBe('true');
    }
  });

  it('keeps explicit appearance authoritative and falls back within that appearance only', () => {
    activationState.selectedScalarAppearance = externalAppearance;
    const explicit = mountReactive({
      ...baseProps,
      renderer: 'knob',
      skin: professionalSkin,
      onChange: vi.fn(),
    });
    expect(explicit.target.querySelector('.pro-knob')).not.toBeNull();
    expect(explicit.target.querySelector('[data-external-scalar-renderer]')).toBeNull();

    const partialExplicit = mountReactive({
      ...baseProps,
      skin: { name: 'Explicit partial' },
      onChange: vi.fn(),
    });
    expect(partialExplicit.target.querySelector('.vc-hbar')).not.toBeNull();
    expect(partialExplicit.target.querySelector('[data-external-scalar-renderer]')).toBeNull();
  });

  it('uses the built-in member when the selected appearance omits the requested renderer', () => {
    activationState.selectedScalarAppearance = {
      name: 'Partial external',
      hbar: fixtureComponent,
    } satisfies Skin;
    const { target } = mountReactive({
      ...baseProps,
      renderer: 'knob',
      onChange: vi.fn(),
    });

    expect(target.querySelector('.vc-knob')).not.toBeNull();
    expect(target.querySelector('[data-external-scalar-renderer]')).toBeNull();
  });

  it('preserves the default built-in UI when no external appearance is selected', () => {
    const { target } = mountReactive({ ...baseProps, onChange: vi.fn() });

    expect(target.querySelector('.vc-hbar')).not.toBeNull();
    expect(target.querySelector('[data-external-scalar-renderer]')).toBeNull();
  });

  it('replaces the external renderer without replacing its binding, policy, or feedback', () => {
    activationState.selectedScalarAppearance = externalAppearance;
    const request = vi.fn();
    const binding = commandBinding(request, {
      phase: 'failed',
      busy: false,
      outcome: { phase: 'failed', error: 'radio rejected' },
      transitionId: 'external-failed',
    });
    const { state, target } = mountReactive({ binding, label: 'External command', renderer: 'hbar' });
    const external = slider(target) as HTMLElement & {
      readonly rendererLease: ContinuousScalarRendererLease;
      readonly rendererSeat: ContinuousScalarRendererSeat;
    };
    const staleLease = external.rendererLease;
    const staleSeat = external.rendererSeat;

    expect(staleLease.view).toEqual(binding.view);
    expect(staleSeat).not.toBe(binding);
    expect(staleSeat.view).toEqual(binding.view);
    expect('destroy' in staleSeat).toBe(false);
    expect(external.getAttribute('data-confirmed')).toBe('20');
    expect(external.getAttribute('data-requested')).toBe('30');
    expect(external.getAttribute('data-phase')).toBe('failed');
    expect(external.getAttribute('data-error')).toBe('radio rejected');
    staleLease.nativeInput(40);
    expect(binding.view).toMatchObject({ draft: 40, confirmed: 20, requested: 30 });
    expect(request).toHaveBeenCalledExactlyOnceWith(40);

    state.skin = { name: 'Explicit built-in fallback' };
    flushSync();
    const replacement = slider(target);
    expect(target.querySelector('.vc-hbar')).not.toBeNull();
    expect(replacement.getAttribute('aria-valuenow')).toBe('20');
    expect(replacement.getAttribute('data-command-phase')).toBe('failed');
    expect(binding.view).toMatchObject({
      draft: null, confirmed: 20, requested: 30, phase: 'failed', error: 'radio rejected',
    });
    expect(target.querySelector('[data-control-feedback-status]')).toBeNull();

    const staleLateLease = staleSeat.attachRenderer();
    staleSeat.cancel('authority');
    staleLateLease.nativeInput(90);
    expect(staleLease.key({ key: 'ArrowRight', fine: false })).toBe(false);
    expect(request).toHaveBeenCalledExactlyOnceWith(40);
    replacement.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(request.mock.calls).toEqual([[40], [30]]);

    state.skin = undefined;
    flushSync();
    const externalA2 = slider(target) as HTMLElement & {
      readonly rendererSeat: ContinuousScalarRendererSeat;
    };
    expect(externalA2.rendererSeat).not.toBe(staleSeat);
    staleSeat.attachRenderer().nativeInput(100);
    expect(externalA2.rendererSeat.attachRenderer().key({ key: 'ArrowRight', fine: false })).toBe(true);
    expect(request.mock.calls).toEqual([[40], [30], [30]]);
    binding.destroy();
  });

  it('does not retarget an A1 callback when A1, B, and A2 use the same renderer component', () => {
    const request = vi.fn();
    const binding = readingBinding(20, request);
    activationState.selectedScalarAppearance = externalAppearance;
    const { state, target } = mountReactive({
      binding, label: 'Repeated component', renderer: 'hbar',
    });
    const nodeA1 = slider(target) as HTMLElement & {
      readonly rendererSeat: ContinuousScalarRendererSeat;
    };
    const seatA1 = nodeA1.rendererSeat;

    state.skin = { ...externalAppearance, name: 'External B' };
    flushSync();
    const nodeB = slider(target) as HTMLElement & {
      readonly rendererSeat: ContinuousScalarRendererSeat;
    };
    expect(nodeB).not.toBe(nodeA1);
    expect(nodeB.rendererSeat).not.toBe(seatA1);
    nodeA1.click();
    seatA1.attachRenderer().nativeInput(70);
    expect(request).not.toHaveBeenCalled();
    nodeB.click();
    expect(request).toHaveBeenCalledExactlyOnceWith(30);

    state.skin = externalAppearance;
    flushSync();
    const nodeA2 = slider(target) as HTMLElement & {
      readonly rendererSeat: ContinuousScalarRendererSeat;
    };
    expect(nodeA2).not.toBe(nodeB);
    expect(nodeA2.rendererSeat).not.toBe(seatA1);
    nodeA1.click();
    nodeB.click();
    expect(request).toHaveBeenCalledTimes(1);
    nodeA2.click();
    expect(request.mock.calls).toEqual([[30], [30]]);
    binding.destroy();
  });

  it('retires its renderer occurrence when an external owner outlives ValueControl', async () => {
    const request = vi.fn();
    const binding = readingBinding(20, request);
    activationState.selectedScalarAppearance = externalAppearance;
    const first = mountReactive({ binding, label: 'Unmounted A', renderer: 'hbar' });
    const nodeA = slider(first.target) as HTMLElement & {
      readonly rendererSeat: ContinuousScalarRendererSeat;
    };
    const seatA = nodeA.rendererSeat;

    components = components.filter((component) => component !== first.component);
    await unmount(first.component);
    const second = mountReactive({ binding, label: 'Current B', renderer: 'hbar' });
    const nodeB = slider(second.target);
    const staleLateLease = seatA.attachRenderer();
    staleLateLease.nativeInput(70);
    seatA.cancel('authority');
    staleLateLease.dispose();

    expect(request).not.toHaveBeenCalled();
    expect(binding.view).toMatchObject({ canonical: 20, displayed: 20 });
    nodeB.click();
    expect(request).toHaveBeenCalledExactlyOnceWith(30);
    binding.destroy();
  });
});

describe('ValueControl raw effective behavior authority', () => {
  it.each([
    ['optimistic', false],
    ['keyboardStep', 25],
  ] as const)('keeps a pending Knob request when ignored raw %s changes', (prop, next) => {
    vi.useFakeTimers();
    try {
      const onChange = vi.fn();
      const { state, target } = mountReactive({
        value: 50,
        min: 0,
        max: 100,
        step: 10,
        optimistic: true,
        keyboardStep: 40,
        label: 'Ignored Knob input',
        renderer: 'knob',
        debounceMs: 50,
        onChange,
      });

      slider(target).dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
      );
      state[prop] = next;
      flushSync();
      vi.advanceTimersByTime(50);

      expect(onChange).toHaveBeenCalledExactlyOnceWith(60);
      expect(target.querySelector('.vc-knob-value')?.textContent).toBe('50');
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps a pending Bipolar request when ignored raw optimistic changes', () => {
    vi.useFakeTimers();
    try {
      const onChange = vi.fn();
      const { state, target } = mountReactive({
        value: 0,
        min: -100,
        max: 100,
        step: 5,
        optimistic: true,
        label: 'Ignored Bipolar preview',
        renderer: 'bipolar',
        debounceMs: 50,
        onChange,
      });

      slider(target).dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
      );
      state.optimistic = false;
      flushSync();
      vi.advanceTimersByTime(50);

      expect(onChange).toHaveBeenCalledExactlyOnceWith(5);
    } finally {
      vi.useRealTimers();
    }
  });

  it('cancels a pending HBar request when raw optimistic changes effective preview', () => {
    vi.useFakeTimers();
    try {
      const onChange = vi.fn();
      const { state, target } = mountReactive({
        ...baseProps,
        optimistic: true,
        debounceMs: 50,
        onChange,
      });

      slider(target).dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
      );
      state.optimistic = false;
      flushSync();
      vi.advanceTimersByTime(50);

      expect(onChange).not.toHaveBeenCalled();
      expect(visibleValue(target)).toContain('20');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('unread default renders no placeholder (MOR-2657)', () => {
  it.each([
    ['hbar', 'hbar', undefined, '.vc-value', '20'],
    ['bipolar', 'bipolar', undefined, '.vc-value', '+20'],
    ['discrete', 'discrete', undefined, '.vc-value', '20'],
    ['knob', 'knob', undefined, '.vc-knob-value', '20'],
    ['professional knob', 'knob', professionalSkin, '.pro-val', '20'],
  ] as const)(
    '%s renders an empty unread value, never a dash, and a known value exactly as before',
    (_name, renderer, skin, valueSelector, knownText) => {
      const unread = mountReactive({
        ...baseProps, value: Number.NaN, renderer, skin, onChange: vi.fn(),
      });
      expect(unread.target.querySelector(valueSelector)?.textContent).toBe('');
      const known = mountReactive({
        ...baseProps, renderer, skin, onChange: vi.fn(),
      });
      expect(known.target.querySelector(valueSelector)?.textContent).toBe(knownText);
    },
  );

  /** Strip comments first — the reservation comments name the widest readout
   *  they reserve for, which the rule check must not count as source text. */
  const withoutComments = (text: string): string => text
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^\s*\/\/.*$/gm, '');
  const sourceOf = (name: string): string =>
    withoutComments(readFileSync(`src/components-v2/controls/value-control/${name}`, 'utf8'));

  it('reserves the HBar/Bipolar/Discrete value box: min-width covers the widest default readout', () => {
    // Widest default-formatted readout the shipped hosts render through these
    // renderers without a displayFn: the IF-shift/PBT bipolar rows, '+1200 Hz'.
    const widest = '+1200 Hz'.length;
    for (const name of ['HBarRenderer.svelte', 'BipolarRenderer.svelte', 'DiscreteRenderer.svelte']) {
      const rule = sourceOf(name).match(/\.vc-value \{([^}]*)\}/);
      expect(rule, name).not.toBeNull();
      const minWidth = Number(rule![1].match(/min-width: (\d+)ch/)?.[1]);
      expect(Number.isFinite(minWidth), name).toBe(true);
      expect(minWidth, name).toBeGreaterThanOrEqual(widest);
      expect(rule![1], name).toContain('tabular-nums');
      // The empty box keeps the line-box metrics of a known value, so the
      // baseline-aligned header cannot re-seat the label when it arrives.
      expect(sourceOf(name), name).toMatch(/\.vc-value:empty::before \{ content: '\\200b'; \}/);
    }
  });

  it('reserves the knob value boxes: min-width covers the widest default readout', () => {
    // Widest default-formatted knob readout without a displayFn: '100%'.
    const widest = '100%'.length;
    const knobRule = sourceOf('KnobRenderer.svelte').match(/\.vc-knob-value \{([^}]*)\}/);
    expect(knobRule).not.toBeNull();
    const knobMin = Number(knobRule![1].match(/min-width: (\d+)ch/)?.[1]);
    expect(Number.isFinite(knobMin)).toBe(true);
    expect(knobMin).toBeGreaterThanOrEqual(widest);
    expect(knobRule![1]).toContain('tabular-nums');
    const proRule = sourceOf('skins/ProfessionalKnob.svelte').match(/\.pro-val \{([^}]*)\}/);
    expect(proRule).not.toBeNull();
    const proMin = Number(proRule![1].match(/min-width: (\d+)ch/)?.[1]);
    expect(Number.isFinite(proMin)).toBe(true);
    expect(proMin).toBeGreaterThanOrEqual(widest);
    expect(proRule![1]).toContain('tabular-nums');
  });
});

describe('disabled sliders stay under the pointer (MOR-6188)', () => {
  it.each(['hbar', 'bipolar', 'discrete', 'knob'] as const)(
    '%s: a disabled slider carries no title of its own, so the wrapper\'s reason is the tooltip',
    (renderer) => {
      const { target } = mountReactive({
        ...baseProps, renderer, disabled: true, title: 'Not supported by this radio', onChange: vi.fn(),
      });
      const control = slider(target);
      expect(control.getAttribute('aria-disabled')).toBe('true');
      expect(control.hasAttribute('title')).toBe(false);
      expect(control.closest('[title]')?.getAttribute('title')).toBe('Not supported by this radio');
    },
  );

  it('the wheel hint returns to the title when the control becomes editable again', () => {
    const node = document.createElement('div');
    node.tabIndex = -1;
    document.body.appendChild(node);
    roots.push(node);
    let view = { editable: false, interactionEpoch: 0 };
    const lease = { get view() { return view; }, wheel: vi.fn() };
    const action = wheelControl(node, { view, lease });
    expect(node.hasAttribute('title')).toBe(false);
    view = { editable: true, interactionEpoch: 0 };
    action.update({ view, lease });
    expect(node.title).toBe('Click or press Enter to adjust with the wheel');
    view = { editable: false, interactionEpoch: 1 };
    action.update({ view, lease });
    expect(node.hasAttribute('title')).toBe(false);
    action.destroy();
    expect(node.hasAttribute('title')).toBe(false);
  });

  it('a press on a non-editable control neither arms it nor lets it take focus', () => {
    const node = document.createElement('div');
    node.tabIndex = -1;
    document.body.appendChild(node);
    roots.push(node);
    let view = { editable: false, interactionEpoch: 0 };
    const lease = { get view() { return view; }, wheel: vi.fn() };
    const action = wheelControl(node, { view, lease });
    const press = () => {
      const event = new PointerEvent('pointerdown', { button: 0, isPrimary: true, cancelable: true });
      node.dispatchEvent(event);
      return event;
    };
    expect(press().defaultPrevented).toBe(true);
    expect(node.dataset.wheelArmed).toBe('false');
    expect(document.activeElement).not.toBe(node);
    view = { editable: true, interactionEpoch: 1 };
    action.update({ view, lease });
    expect(press().defaultPrevented).toBe(false);
    expect(node.dataset.wheelArmed).toBe('true');
    action.destroy();
  });
});

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { flushSync, mount, unmount } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';

const activation = vi.hoisted(() => ({ selected: undefined as unknown }));
const capture = vi.hoisted(() => ({
  bindings: [] as unknown[], leases: [] as Array<{ binding: unknown; lease: unknown }>,
}));
vi.mock('../../component-kits/activation', () => ({
  getSelectedScalarAppearance: () => activation.selected,
}));
vi.mock('../../primitives/scalar/continuous-scalar.svelte', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../primitives/scalar/continuous-scalar.svelte')>();
  return {
    ...actual,
    createContinuousScalar: (...args: Parameters<typeof actual.createContinuousScalar>) => {
      const binding = actual.createContinuousScalar(...args);
      const attachRenderer = binding.attachRenderer.bind(binding);
      binding.attachRenderer = () => {
        const lease = attachRenderer();
        capture.leases.push({ binding, lease });
        return lease;
      };
      capture.bindings.push(binding);
      return binding;
    },
  };
});

import ExternalScalarRenderer from '../../components-v2/controls/value-control/__tests__/ExternalScalarRendererFixture.svelte';
import type { Skin } from '../../components-v2/controls/value-control/skin';
import type { CommandScalarFeedback, ContinuousScalarRendererLease }
  from '../../primitives/scalar/continuous-scalar.svelte';
import DspScalarHostFixture from './fixtures/DspScalarHostFixture.svelte';
import { topologyFixtures, withDsp } from '../fixtures/topologies';
import type { RadioViewModel } from '../radio-view-model';
import type { DspScalarFeedback, DspScalarField, DspScalarPresentation } from '../dsp-scalars';

const FIELDS = ['nbLevel', 'nbWidth'] as const satisfies readonly DspScalarField[];
const CONFIRMED: Readonly<Record<DspScalarField, number>> = {
  nbLevel: 64, nbDepth: 5, nbWidth: 2, nrLevel: 8,
  notchFreq: 128, manualNotchWidth: 1, agcTimeConstant: 4,
};
function commandFeedback(
  field: DspScalarField, over: Partial<CommandScalarFeedback> = {},
): Readonly<CommandScalarFeedback> {
  return Object.freeze({
    confirmed: CONFIRMED[field], target: null, requestedTarget: null,
    phase: 'idle', busy: false, availability: 'available', outcome: null,
    lifecycleId: null, transitionId: null, providerGeneration: 3, sessionEpoch: 7,
    scope: Object.freeze({ control: field === 'nbLevel' ? 'nb-level' : 'nb-width', receiver: 0 }),
    repeatPolicy: 'latest-target-wins', ...over,
  });
}
function feedback(
  over: Partial<Record<DspScalarField, Readonly<CommandScalarFeedback>>> = {},
): DspScalarFeedback {
  return Object.freeze({
    nbLevel: over.nbLevel ?? commandFeedback('nbLevel'),
    nbDepth: over.nbDepth ?? commandFeedback('nbDepth'),
    nbWidth: over.nbWidth ?? commandFeedback('nbWidth'),
    nrLevel: over.nrLevel ?? commandFeedback('nrLevel'),
    notchFreq: over.notchFreq ?? commandFeedback('notchFreq'),
    manualNotchWidth: over.manualNotchWidth ?? commandFeedback('manualNotchWidth'),
    agcTimeConstant: over.agcTimeConstant ?? commandFeedback('agcTimeConstant'),
  });
}
const view = (): RadioViewModel => withDsp(topologyFixtures['1/single']);

type RendererNode = HTMLButtonElement & { readonly rendererLease: ContinuousScalarRendererLease };
type Props = {
  view: RadioViewModel; feedback: DspScalarFeedback;   presentation: 'grouped' | 'independent' | 'nr' | 'notch-status';
  scalarPresentation?: Readonly<DspScalarPresentation>; nbLevelMax?: number;
  nbLevelPercent?: boolean; onLevelChange?: (field: DspScalarField, value: number) => void;
  scalarAppearance?: Skin; presentationIsCurrent?: () => boolean;
};
let target: HTMLDivElement;
beforeEach(() => {
  target = document.createElement('div');
  document.body.appendChild(target);
  activation.selected = {
    name: 'DSP test appearance', hbar: ExternalScalarRenderer, knob: ExternalScalarRenderer,
  } satisfies Skin;
  capture.bindings = [];
  capture.leases = [];
});
afterEach(() => { activation.selected = undefined; target.remove(); });

function render(over: Partial<Props> = {}) {
  const onLevelChange = vi.fn(over.onLevelChange ?? (() => {}));
  const props = proxy<Props>({
    view: view(), feedback: feedback(), presentation: 'grouped', ...over, onLevelChange,
  });
  const component = mount(DspScalarHostFixture, { target, props });
  flushSync();
  const row = (field: DspScalarField) =>
    target.querySelector<HTMLElement>(`[data-testid="dsp-${field}"]`);
  const scalar = (field: DspScalarField) =>
    row(field)?.querySelector<RendererNode>('[data-external-scalar-renderer]');
  return { props, onLevelChange, row, scalar, dispose: () => unmount(component) };
}
function currentLease(binding: unknown): ContinuousScalarRendererLease {
  for (let index = capture.leases.length - 1; index >= 0; index -= 1) {
    const entry = capture.leases[index]!;
    if (entry.binding === binding) return entry.lease as ContinuousScalarRendererLease;
  }
  throw new Error('renderer lease not captured');
}

describe('two-scalar DSP family host', () => {
  it.each(['The provider refused this receiver NB level.', undefined])('puts receiver explanation %j on the actual disabled scalar', (message) => {
    activation.selected = undefined;
    const model = view();
    model.dsp!.nbLevel = { reading: { status: 'unknown' },
      availability: { structural: true, operational: false, message } };
    const r = render({ view: model });
    const row = r.row('nbLevel')!;
    expect(row.title.split('\n')[1]).toBe(message ?? 'Not yet observed');
    const slider = row.querySelector<HTMLElement>('[role="slider"]')!;
    expect(slider.getAttribute('aria-disabled')).toBe('true');
    const description = slider.getAttribute('aria-describedby')!;
    expect(description).toBeTruthy();
    expect(description.split(/\s+/).map(id => document.getElementById(id)?.textContent).join(' ')).toContain(row.title.split('\n')[1]);
    r.dispose();
  });
  it('places both handles through the real Surface with five native and four finite controls', () => {
    const r = render();
    expect(capture.bindings).toHaveLength(2);
    expect(target.querySelectorAll('[data-external-scalar-renderer]')).toHaveLength(2);
    expect(target.querySelectorAll('.dsp-surface input[type="range"]')).toHaveLength(5);
    for (const field of FIELDS) {
      expect(r.row(field)?.closest('[data-testid="dsp-surface"]')).not.toBeNull();
      expect(target.querySelectorAll(`[data-testid="dsp-${field}"]`)).toHaveLength(1);
    }
    for (const field of ['nrActive', 'nbActive', 'notchMode', 'agcMode']) {
      expect(target.querySelectorAll(`[data-testid="dsp-${field}"]`)).toHaveLength(1);
    }
    r.props.presentation = 'independent';
    r.props.scalarPresentation = { form: 'knob', compact: true, showLabel: false, showValue: false };
    flushSync();
    expect(target.querySelectorAll('[data-testid="independent-dsp-scalars"]')).toHaveLength(1);
    expect(target.querySelectorAll('[data-external-scalar-renderer]')).toHaveLength(2);
    expect(capture.bindings).toHaveLength(2);
    expect(target.querySelectorAll('.dsp-surface input[type="range"]')).toHaveLength(5);
    r.dispose();
  });

  it.each([
    ['hbar', 'knob', 'hbar'], ['knob', 'hbar', 'knob'],
  ] as const)('preserves both bindings and fences stale leases across %s-%s-%s and teardown',
    (first, middle, last) => {
      activation.selected = undefined;
      const r = render({ presentation: 'independent', scalarPresentation: { form: first } });
      const bindings = [...capture.bindings];
      const stale = bindings.map(currentLease);
      const tokens = stale.map(lease => lease.beginPointer());
      r.props.scalarPresentation = { form: middle };
      flushSync();
      expect(capture.bindings).toEqual(bindings);
      for (const [index, lease] of stale.entries()) {
        expect(lease.beginPointer()).toBeNull();
        const token = tokens[index];
        if (token !== null) { lease.pointer(token, 9); lease.endPointer(token); }
        lease.nativeInput(9);
        lease.wheel({ direction: 1, fine: false });
        expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(false);
      }
      const middleLeases = bindings.map(currentLease);
      r.props.scalarPresentation = { form: last };
      flushSync();
      expect(capture.bindings).toEqual(bindings);
      for (const lease of middleLeases) {
        lease.nativeInput(7);
        lease.wheel({ direction: -1, fine: true });
        expect(lease.key({ key: 'ArrowLeft', fine: true })).toBe(false);
      }
      const current = bindings.map(currentLease);
      const teardownTokens = current.map(lease => lease.beginPointer());
      r.dispose();
      for (const [index, lease] of current.entries()) {
        expect(lease.beginPointer()).toBeNull();
        const token = teardownTokens[index];
        if (token !== null) { lease.pointer(token, 7); lease.endPointer(token); }
        lease.nativeInput(7);
        lease.wheel({ direction: 1, fine: false });
        expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(false);
      }
      expect(r.onLevelChange).not.toHaveBeenCalled();
    });

  it.each(['hbar', 'knob'] as const)(
    'uses six native range keys, one-step wheel, inert reset, and immediate optimistic input in %s',
    (form) => {
      activation.selected = undefined;
      const r = render({ presentation: 'independent', scalarPresentation: { form } });
      const lease = currentLease(capture.bindings[0]);
      for (const key of ['ArrowRight', 'ArrowLeft', 'ArrowUp', 'ArrowDown', 'Home', 'End']) {
        expect(lease.key({ key, fine: true })).toBe(true);
      }
      lease.wheel({ direction: 1, fine: true });
      lease.nativeInput(64.6);
      const callsBeforeReset = r.onLevelChange.mock.calls.length;
      lease.reset();
      expect(r.onLevelChange.mock.calls).toEqual([
        ['nbLevel', 65], ['nbLevel', 64], ['nbLevel', 65], ['nbLevel', 64],
        ['nbLevel', 0], ['nbLevel', 255], ['nbLevel', 255], ['nbLevel', 65],
      ]);
      expect(r.onLevelChange).toHaveBeenCalledTimes(callsBeforeReset);
      expect(lease.view.displayed).toBe(65);
      r.dispose();
    });

  it('keeps NB Level raw, caps-bounded, and percent-formatted without rescaling commands', () => {
    const r = render({ nbLevelMax: 200, nbLevelPercent: true });
    const level = r.scalar('nbLevel')!;
    expect(currentLease(capture.bindings[0]).view.domain).toMatchObject({ min: 0, max: 200, step: 1 });
    expect(level.dataset.confirmed).toBe('64');
    expect(level.dataset.display).toBe('32%');
    level.click();
    expect(r.onLevelChange).toHaveBeenCalledExactlyOnceWith('nbLevel', 65);
    r.props.nbLevelPercent = false;
    flushSync();
    expect(r.scalar('nbLevel')?.dataset.display).toBe('65');
    r.dispose();
  });

  // MOR-2688 S4b: `formatValue`'s NaN/null/Infinity guard now enters
  // through `finiteValue`. A read value renders its exact text, and a
  // confirmed NaN renders `''` — red under a `finiteValue` mutation that
  // accepts NaN.
  it('renders a read value exactly and a confirmed NaN as EMPTY (MOR-2688 S4b)', () => {
    const r = render();
    expect(r.row('nbLevel')?.querySelector('[data-canonical-value]')?.textContent).toBe('64');
    r.props.feedback = feedback({ nbLevel: commandFeedback('nbLevel', { confirmed: Number.NaN }) });
    flushSync();
    expect(r.row('nbLevel')?.querySelector('[data-canonical-value]')?.textContent).toBe('');
    r.dispose();
  });

  it('keeps a null NR domain unknown, disabled, and command-inert', () => {
    const current = view();
    const r = render({
      presentation: 'nr',
      view: { ...current, dsp: { ...current.dsp!, nrLevelProjection: {
        value: null, domain: null, adjustable: false,
      } } },
      feedback: feedback({ nrLevel: commandFeedback('nrLevel', {
        confirmed: null, phase: 'unavailable', availability: 'unavailable',
      }) }),
    });
    const nr = r.scalar('nrLevel')!;
    expect(nr.getAttribute('aria-disabled')).toBe('true');
    // MOR-2527: an unread value renders no text — never a `?`.
    expect(nr.dataset.display).toBe('');
    nr.click();
    expect(r.onLevelChange).not.toHaveBeenCalled();
    r.dispose();
  });

  it('passes current global NB Width lifecycle, errors, and receiver-0 evidence through one binding', () => {
    const r = render({ feedback: feedback({ nbWidth: commandFeedback('nbWidth', {
      target: 3, requestedTarget: 3, phase: 'submitted', busy: true,
      lifecycleId: 'width-3', transitionId: 'width-submitted-3',
    }) }) });
    const binding = capture.bindings[1];
    expect(r.row('nbWidth')?.dataset).toMatchObject({
      feedbackControl: 'nb-width', feedbackReceiver: '0',
    });
    expect(r.scalar('nbWidth')?.dataset).toMatchObject({ confirmed: '2', requested: '3', phase: 'submitted' });
    r.props.feedback = feedback({ nbWidth: commandFeedback('nbWidth', {
      confirmed: 3, requestedTarget: 3, phase: 'confirmed', busy: false,
      lifecycleId: 'width-3', transitionId: 'width-confirmed-3', outcome: { phase: 'confirmed' },
    }) });
    flushSync();
    expect(r.scalar('nbWidth')?.dataset.phase).toBe('confirmed');
    r.props.feedback = feedback({ nbWidth: commandFeedback('nbWidth', {
      confirmed: 3, requestedTarget: 4, phase: 'failed', busy: false,
      lifecycleId: 'width-4', transitionId: 'width-failed-4',
      outcome: { phase: 'failed', error: 'radio refused' },
    }) });
    flushSync();
    expect(r.scalar('nbWidth')?.dataset).toMatchObject({ phase: 'failed', error: 'radio refused' });
    r.props.feedback = feedback({ nbWidth: commandFeedback('nbWidth', {
      confirmed: null, availability: 'unavailable', phase: 'unavailable',
    }) });
    flushSync();
    expect(r.scalar('nbWidth')?.getAttribute('aria-disabled')).toBe('true');
    // MOR-2527: an unread value renders no text — never a `?`.
    expect(r.scalar('nbWidth')?.dataset.display).toBe('');
    expect(capture.bindings[1]).toBe(binding);
    r.dispose();
  });

  it('distinguishes structural absence from visible unknown/unavailable feedback', () => {
    const current = view();
    const r = render({
      view: { ...current, dsp: { ...current.dsp!,
        nbLevel: { ...current.dsp!.nbLevel, availability: { structural: false, operational: false } },
        nbWidth: { reading: { status: 'unknown' }, availability: { structural: true, operational: false } },
      } },
      feedback: feedback({ nbWidth: commandFeedback('nbWidth', {
        confirmed: null, availability: 'unavailable', phase: 'unavailable',
      }) }),
    });
    expect(r.row('nbLevel')).toBeNull();
    expect(r.row('nbWidth')).not.toBeNull();
    expect(r.scalar('nbWidth')?.getAttribute('aria-disabled')).toBe('true');
    // MOR-2527: an unread value carries no placeholder anywhere, including
    // the accessible value text — never a `?`.
    expect(r.scalar('nbWidth')?.dataset.accessibilityValueText).not.toContain('?');
    r.dispose();
  });

  // MOR-2704 G4: a read (known) but not operational field refuses its action
  // through the one exported `usable` gate and keeps the old disabled reason.
  // Red under a mutation of `usable` that drops the `operational` check.
  it('refuses the action for a read-but-not-operational field and keeps its disabled reason (MOR-2704 G4)', () => {
    const current = view();
    const r = render({
      view: { ...current, dsp: { ...current.dsp!,
        nbWidth: { reading: { status: 'known', value: 2 },
          availability: { structural: true, operational: false } } } },
    });
    expect(r.row('nbWidth')?.dataset.disabledReason).toBe('field-not-observed');
    r.scalar('nbWidth')?.click();
    expect(r.onLevelChange).not.toHaveBeenCalled();
    r.dispose();
  });

  it('reads replacement callbacks and feedback without remounting bindings', () => {
    const r = render();
    const bindings = [...capture.bindings];
    const replacement = vi.fn();
    r.props.onLevelChange = replacement;
    r.props.feedback = feedback({ nbLevel: commandFeedback('nbLevel', {
      confirmed: 64, target: 65, requestedTarget: 65, phase: 'submitted', busy: true,
      lifecycleId: 'level-65', transitionId: 'level-submitted-65',
    }) });
    flushSync();
    expect(r.scalar('nbLevel')?.dataset.requested).toBe('65');
    r.scalar('nbLevel')?.click();
    expect(replacement).toHaveBeenCalledExactlyOnceWith('nbLevel', 65);
    expect(r.onLevelChange).not.toHaveBeenCalled();
    expect(capture.bindings).toEqual(bindings);
    r.dispose();
  });

  it('exposes actual slider accessibility and retires stale HBar status for one fresh lane', () => {
    activation.selected = undefined;
    const failed = (transitionId: string) => feedback({ nbLevel: commandFeedback('nbLevel', {
      confirmed: 64, requestedTarget: 65, phase: 'failed', busy: false,
      lifecycleId: 'level-65', transitionId, outcome: { phase: 'failed', error: 'radio refused' },
    }) });
    const r = render({
      presentation: 'independent', scalarPresentation: { form: 'hbar' },
      nbLevelPercent: true, feedback: failed('failed-hbar'),
    });
    const bindings = [...capture.bindings];
    const live = () => target.querySelectorAll('[role="status"][aria-live="polite"]');
    const slider = r.row('nbLevel')!.querySelector<HTMLElement>('[role="slider"]')!;
    expect(slider.getAttribute('aria-label')).toBe('NB level');
    expect(slider.getAttribute('aria-valuetext')).toContain('NB level: 25%');
    expect(slider.getAttribute('aria-valuetext')).toContain('radio refused');
    expect(target.querySelectorAll('[data-feedback-lane="nbLevel"]')).toHaveLength(1);
    expect(live()).toHaveLength(1);
    r.props.scalarPresentation = { form: 'knob' };
    flushSync();
    expect(capture.bindings).toEqual(bindings);
    expect(target.querySelector('[data-feedback-lane="nbLevel"]')).toBeNull();
    expect(live()).toHaveLength(0);
    r.props.feedback = failed('failed-knob');
    flushSync();
    expect(live()).toHaveLength(1);
    expect(target.querySelector('[data-feedback-lane="nbLevel"]')).toBeNull();
    r.props.scalarPresentation = { form: 'hbar' };
    flushSync();
    expect(live()).toHaveLength(0);
    r.props.feedback = failed('failed-hbar-fresh');
    flushSync();
    expect(target.querySelectorAll('[data-feedback-lane="nbLevel"]')).toHaveLength(1);
    expect(live()).toHaveLength(1);
    r.dispose();
  });

  it('forwards scalarAppearance to the renderer and fences a lease whose presentationIsCurrent is false', () => {
    activation.selected = undefined;
    const r = render({
      scalarAppearance: {
        name: 'DSP scalar host external appearance', hbar: ExternalScalarRenderer, knob: ExternalScalarRenderer,
      },
      presentationIsCurrent: () => false,
    });
    // With no global appearance configured, the explicit prop is the only
    // source of a skin — its reaching the renderer is what makes the
    // external marker render instead of a bare native slider.
    expect(target.querySelectorAll('[data-external-scalar-renderer]')).toHaveLength(2);
    const lease = r.scalar('nbLevel')!.rendererLease;
    expect(lease.beginPointer()).toBeNull();
    lease.nativeInput(65);
    lease.wheel({ direction: 1, fine: false });
    expect(lease.key({ key: 'ArrowRight', fine: false })).toBe(false);
    expect(r.onLevelChange).not.toHaveBeenCalled();
    r.dispose();
  });
});

describe('manual-notch pending status units (MOR-2635)', () => {
  // The FTX-1's published `controls.manual_notch_freq` domain, as the
  // view-model adapter already projects it: raw 1..320 ↔ 10..3200 Hz.
  const FTX1_NOTCH_DOMAIN = { min: 10, max: 3200, step: 10, origin: 10 } as const;

  function notchView(hz: number, domain?: typeof FTX1_NOTCH_DOMAIN): RadioViewModel {
    const current = view();
    return {
      ...current,
      dsp: {
        ...current.dsp!,
        notchFreq: {
          ...current.dsp!.notchFreq,
          reading: { status: 'known' as const, value: hz },
        },
        ...(domain === undefined ? {} : { notchFreqDomain: domain }),
      },
    };
  }

  function pendingNotch(confirmed: number, target: number): DspScalarFeedback {
    return feedback({
      notchFreq: commandFeedback('notchFreq', {
        confirmed, target, requestedTarget: target,
        phase: 'submitted', busy: true,
        lifecycleId: 'notch-pending', transitionId: 'notch-submitted',
        scope: Object.freeze({ control: 'notch-position', receiver: 0 }),
      }),
    });
  }

  function notchStatus(r: ReturnType<typeof render>): string {
    return r.row('notchFreq')?.querySelector('[data-command-status]')?.textContent ?? '';
  }

  it('FTX-1: a decoded pending target shows 1600 Hz for requested and confirmed alike', () => {
    const r = render({
      presentation: 'notch-status',
      scalarPresentation: { form: 'hbar' },
      view: notchView(1600, FTX1_NOTCH_DOMAIN),
      feedback: pendingNotch(1600, 1600),
    });
    const status = notchStatus(r);
    expect(status).toContain('requested 1600');
    expect(status).toContain('confirmed 1600');
    r.dispose();
  });

  it('FTX-1 overlap: confirmed 160 Hz and requested 1600 Hz stay distinct', () => {
    const r = render({
      presentation: 'notch-status',
      scalarPresentation: { form: 'hbar' },
      view: notchView(160, FTX1_NOTCH_DOMAIN),
      feedback: pendingNotch(160, 1600),
    });
    const status = notchStatus(r);
    expect(status).toContain('requested 1600');
    expect(status).toContain('confirmed 160');
    expect(status).not.toContain('confirmed 1600');
    r.dispose();
  });

  it('raw fallback: a published domain with a raw reading shows both halves raw', () => {
    const r = render({
      presentation: 'notch-status',
      scalarPresentation: { form: 'hbar' },
      view: notchView(40, FTX1_NOTCH_DOMAIN),
      feedback: pendingNotch(40, 160),
    });
    const status = notchStatus(r);
    expect(status).toContain('requested 160');
    expect(status).toContain('confirmed 40');
    expect(status).not.toContain('1600');
    r.dispose();
  });

  it('IC-family: no published domain keeps requested and confirmed raw', () => {
    const r = render({
      presentation: 'notch-status',
      scalarPresentation: { form: 'hbar' },
      view: notchView(128),
      feedback: pendingNotch(128, 160),
    });
    const status = notchStatus(r);
    expect(status).toContain('requested 160');
    expect(status).toContain('confirmed 128');
    expect(status).not.toContain('1600');
    r.dispose();
  });
});

describe('the scalar host CSS keeps the value slot width floor (MOR-2527)', () => {
  // jsdom computes no layout; this checks the declaration is written, not
  // that it guarantees no shift.
  it('reserves the canonical value slot width in the host CSS', () => {
    const source = readFileSync('src/semantic/DspScalarHost.svelte', 'utf8');
    expect(source).toMatch(/\.dsp-scalar > output \{[^}]*min-width: 6ch/);
  });
});

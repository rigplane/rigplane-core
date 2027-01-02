import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';
import type { FiniteControlAppearance } from '../../primitives/control-instruments/control-instrument-renderer.svelte';
import { createFiniteRendererContext } from '../../primitives/control-instruments/control-instrument-renderer.svelte';
import FiniteControlRendererFixture, {
  resetRetainedInvocations, retainedInvocations,
} from '../../primitives/control-instruments/__tests__/support/FiniteControlRendererFixture.svelte';
import type { DspFiniteChoiceValue, DspNotchMode } from '../dsp-instruments';
import type { DspViewModel, RadioViewModel } from '../radio-view-model';
import type {
  ControlOutcomePhase, ControlOutcomeView,
} from '../../lib/runtime/adapters/pending-intent-table';
import type { DspControlOutcomes } from '../DspInstrumentHost.svelte';
import { topologyFixtures, withDsp } from '../fixtures/topologies';
import DspInstrumentHostFixture from './fixtures/DspInstrumentHostFixture.svelte';

const outcome = (
  control: 'nb' | 'nr' | 'agc',
  phase: ControlOutcomePhase,
  requested: boolean | number | null,
): ControlOutcomeView => ({
  control,
  receiver: 0,
  phase,
  requested,
  textKey: phase === 'refused' ? 'core.toast.commandRefused'
    : phase === 'not-applied' ? 'core.toast.commandNotApplied'
    : phase === 'no-answer' ? 'core.toast.commandNoAnswer' : null,
  commandId: `test-${control}`,
});
const outcomesWith = (patch: Partial<DspControlOutcomes>): DspControlOutcomes => ({
  nb: null, nr: null, agc: null, ...patch,
});

const base = (): RadioViewModel => withDsp(topologyFixtures['1/single']);
const appearance = {
  action: FiniteControlRendererFixture as FiniteControlAppearance<DspFiniteChoiceValue>['action'],
  toggle: FiniteControlRendererFixture as FiniteControlAppearance<DspFiniteChoiceValue>['toggle'],
  choice: FiniteControlRendererFixture as FiniteControlAppearance<DspFiniteChoiceValue>['choice'],
} satisfies FiniteControlAppearance<DspFiniteChoiceValue>;

let target: HTMLDivElement;
beforeEach(() => {
  target = document.createElement('div');
  document.body.appendChild(target);
  resetRetainedInvocations();
});
afterEach(() => target.remove());

function field(view: RadioViewModel, name: keyof DspViewModel, reading: unknown): RadioViewModel {
  return {
    ...view,
    dsp: { ...view.dsp!, [name]: { ...view.dsp![name], reading } } as DspViewModel,
  };
}

describe('DspInstrumentHost finite ownership', () => {
  it.each(['The provider refused this receiver NR state.', undefined])('explains disabled receiver toggle %j', (message) => {
    const view = base();
    view.dsp!.nrActive = { reading: { status: 'unknown' },
      availability: { structural: true, operational: false, message } };
    const component = mount(DspInstrumentHostFixture, { target, props: { view, presentation: 'independent' } });
    flushSync();
    const button = target.querySelector<HTMLButtonElement>('[data-testid="dsp-nrActive"]')!;
    expect(button.disabled).toBe(true);
    expect(button.title.split('\n')[1]).toBe(message ?? 'Not yet observed');
    unmount(component);
  });
  it('keeps all four native handles honest across grouped and independent arrangements', () => {
    const onToggle = vi.fn();
    const props = proxy({
      view: base(), presentation: 'grouped' as 'grouped' | 'independent',
      outcomes: outcomesWith({ nr: outcome('nr', 'pending', false) }), onToggle,
    });
    const component = mount(DspInstrumentHostFixture, { target, props });
    flushSync();
    const nr = target.querySelector<HTMLButtonElement>('[data-testid="dsp-nrActive"]')!;
    expect(target.querySelectorAll('[data-testid="dsp-surface"] button')).toHaveLength(8);
    expect(nr.getAttribute('aria-pressed')).toBe('true');
    expect(nr.dataset.pendingStatus).toBe('pending');
    nr.click();
    expect(onToggle).toHaveBeenCalledExactlyOnceWith('nrActive', false);

    props.presentation = 'independent';
    flushSync();
    expect(target.querySelector('[data-testid="dsp-surface"]')).toBeNull();
    expect(target.querySelectorAll('[data-testid="independent-dsp-composition"] button')).toHaveLength(8);
    expect(target.querySelector('[data-testid="dsp-nrActive"]')?.getAttribute('aria-pressed')).toBe('true');
    unmount(component);
  });

  it('revokes real A-B-A external callbacks while same-context facts stay live', () => {
    const onToggle = vi.fn();
    const a = createFiniteRendererContext(), b = createFiniteRendererContext();
    const props = proxy({
      view: base(), presentation: 'independent' as const, finiteAppearance: appearance,
      rendererContext: a, onToggle,
    });
    const component = mount(DspInstrumentHostFixture, { target, props });
    flushSync();
    const staleA = retainedInvocations.get('NR')!;
    expect(target.querySelector('[data-testid="external-NR"]')?.getAttribute('aria-pressed')).toBe('true');

    props.rendererContext = b;
    flushSync();
    const activeB = retainedInvocations.get('NR')!;
    staleA();
    expect(onToggle).not.toHaveBeenCalled();
    props.view = field(props.view, 'nrActive', { status: 'known', value: false });
    flushSync();
    expect(target.querySelector('[data-testid="external-NR"]')?.getAttribute('aria-pressed')).toBe('false');
    activeB();
    expect(onToggle).toHaveBeenCalledExactlyOnceWith('nrActive', true);

    props.rendererContext = a;
    flushSync();
    activeB();
    expect(onToggle).toHaveBeenCalledTimes(1);
    const activeA2 = retainedInvocations.get('NR')!;
    unmount(component);
    activeA2();
    expect(onToggle).toHaveBeenCalledTimes(1);
  });

  it('keeps a selected external appearance inert without renderer authority', () => {
    const component = mount(DspInstrumentHostFixture, { target, props: {
      view: base(), presentation: 'independent', finiteAppearance: appearance, rendererContext: null,
    } });
    flushSync();
    expect(target.querySelectorAll('[data-testid^="external-"]')).toHaveLength(0);
    expect(target.querySelectorAll('[data-testid^="dsp-"]')).toHaveLength(0);
    unmount(component);
  });

  // MOR-2704 G2: the imported `usable` gate (the host's wrapper passes the
  // field key into `dsp?.[field]`) — a field read but not operational
  // refuses the action, with the same disabled-reason output as before (the
  // mutation mini pins this red when the gate's `operational` check is
  // dropped).
  it('refuses a read-but-not-operational toggle and keeps its reason output', () => {
    const onToggle = vi.fn();
    const view = base();
    const readNotOperational = { ...view, dsp: { ...view.dsp!, nrActive: {
      availability: { structural: true, operational: false },
      reading: { status: 'known', value: true },
    } } as DspViewModel };
    const component = mount(DspInstrumentHostFixture, { target,
      props: { view: readNotOperational, presentation: 'grouped', onToggle } });
    flushSync();
    const nr = target.querySelector<HTMLButtonElement>('[data-testid="dsp-nrActive"]')!;
    expect(nr.disabled).toBe(true);
    expect(nr.getAttribute('data-disabled-reason')).toBe('field-not-observed');
    nr.click();
    expect(onToggle).not.toHaveBeenCalled();
    unmount(component);
  });

  // MOR-7248: a layout may render the same handle snippet more than
  // once. Each placement owns its ids (see `InstrumentPlacement`), and the
  // press-and-hold swallow is scoped to the pressed placement.
  describe('repeated placements', () => {
    const slot = (name: string): HTMLElement =>
      target.querySelector<HTMLElement>(`[data-slot="${name}"]`)!;
    const slotButton = (name: string, testid: string): HTMLButtonElement =>
      slot(name).querySelector<HTMLButtonElement>(`[data-testid="${testid}"]`)!;
    const expectUniqueIds = (): void => {
      const ids = [...target.querySelectorAll('[id]')].map((node) => node.id);
      expect(new Set(ids).size).toBe(ids.length);
    };
    const describedTargets = (button: Element): HTMLElement[] =>
      (button.getAttribute('aria-describedby') ?? '').split(' ').filter(Boolean)
        .map((id) => document.getElementById(id)!);

    it('gives two waiting NR copies distinct ids that resolve inside their own placement', () => {
      const props = proxy({
        view: base(), presentation: 'repeated' as const,
        outcomes: outcomesWith({ nr: outcome('nr', 'pending', true) }),
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      expectUniqueIds();
      for (const name of ['nr-a', 'nr-b']) {
        const root = slot(name);
        const button = slotButton(name, 'dsp-nrActive');
        expect(button.dataset.pendingStatus).toBe('pending');
        const nodes = describedTargets(button);
        expect(nodes.length).toBeGreaterThan(0);
        for (const node of nodes) {
          expect(root.contains(node)).toBe(true);
          expect(node.textContent).not.toBe('');
        }
      }
      unmount(component);
    });

    it('moves a normal and a compact NR through waiting to confirmed together, with one callback per click', () => {
      const onToggle = vi.fn();
      const props = proxy({
        view: base(), presentation: 'repeated' as const,
        outcomes: outcomesWith({ nr: outcome('nr', 'pending', true) }), onToggle,
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      const normal = slotButton('nr-a', 'dsp-nrActive');
      const compact = slotButton('nr-compact-a', 'dsp-compact-nr');
      expect(normal.dataset.pendingStatus).toBe('pending');
      expect(compact.dataset.pendingStatus).toBe('pending');
      props.outcomes = outcomesWith({});
      flushSync();
      for (const button of [normal, compact]) {
        expect(button.dataset.pendingStatus).toBe('confirmed');
        expect(button.getAttribute('aria-pressed')).toBe('true');
      }
      normal.click();
      expect(onToggle).toHaveBeenCalledExactlyOnceWith('nrActive', false);
      unmount(component);
    });

    it('disables both unavailable NR copies with their own reason text', () => {
      const onToggle = vi.fn();
      const view = base();
      const message = 'The provider refused this receiver NR state.';
      view.dsp!.nrActive = { reading: { status: 'unknown' },
        availability: { structural: true, operational: false, message } };
      const props = proxy({ view, presentation: 'repeated' as const, onToggle });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      expectUniqueIds();
      const reasonIds = new Set<string>();
      for (const name of ['nr-a', 'nr-b']) {
        const root = slot(name);
        const button = slotButton(name, 'dsp-nrActive');
        expect(button.disabled).toBe(true);
        const nodes = describedTargets(button);
        expect(nodes.length).toBeGreaterThan(0);
        for (const node of nodes) {
          expect(root.contains(node)).toBe(true);
          expect(node.textContent).toBe(message);
          reasonIds.add(node.id);
        }
        button.click();
      }
      // Same reason, two distinct nodes — one per placement.
      expect(reasonIds.size).toBe(2);
      expect(onToggle).not.toHaveBeenCalled();
      unmount(component);
    });

    it('returns both copies to the confirmed reading when pending clears without confirmation', () => {
      const props = proxy({
        view: base(), presentation: 'repeated' as const,
        outcomes: outcomesWith({ nr: outcome('nr', 'pending', true) }),
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      const buttons = [slotButton('nr-a', 'dsp-nrActive'), slotButton('nr-b', 'dsp-nrActive')];
      expect(buttons.map((button) => button.dataset.pendingStatus)).toEqual(['pending', 'pending']);
      props.outcomes = outcomesWith({});
      flushSync();
      for (const button of buttons) {
        expect(button.dataset.pendingStatus).toBe('confirmed');
        expect(button.getAttribute('aria-pressed')).toBe('true');
        expect(button.hasAttribute('aria-describedby')).toBe(false);
      }
      unmount(component);
    });

    it('keeps focus on the clicked copy through pending and confirmed', () => {
      const onToggle = vi.fn();
      const props = proxy({
        view: base(), presentation: 'repeated' as const,
        outcomes: outcomesWith({}), onToggle,
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      const first = slotButton('nr-a', 'dsp-nrActive');
      const second = slotButton('nr-b', 'dsp-nrActive');
      first.focus();
      first.click();
      expect(onToggle).toHaveBeenCalledTimes(1);
      props.outcomes = outcomesWith({ nr: outcome('nr', 'pending', true) });
      flushSync();
      expect(document.activeElement).toBe(first);
      props.outcomes = outcomesWith({});
      flushSync();
      expect(document.activeElement).toBe(first);
      expect(document.activeElement).not.toBe(second);
      unmount(component);
    });

    it('does not let a hold on one copy swallow the click on another', () => {
      vi.useFakeTimers();
      try {
        const onToggle = vi.fn();
        const onOpenSettings = vi.fn();
        const props = proxy({
          view: base(), presentation: 'repeated' as const, onToggle, onOpenSettings,
        });
        const component = mount(DspInstrumentHostFixture, { target, props });
        flushSync();
        const first = slotButton('nr-compact-a', 'dsp-compact-nr');
        const second = slotButton('nr-compact-b', 'dsp-compact-nr');
        first.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
        expect(onOpenSettings).not.toHaveBeenCalled();
        vi.advanceTimersByTime(500);
        expect(onOpenSettings).toHaveBeenCalledExactlyOnceWith('nr');
        second.click();
        expect(onToggle).toHaveBeenCalledExactlyOnceWith('nrActive', false);
        // A fresh hold on the first copy still swallows its own completing click.
        first.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
        vi.advanceTimersByTime(500);
        expect(onOpenSettings).toHaveBeenCalledTimes(2);
        first.click();
        expect(onToggle).toHaveBeenCalledTimes(1);
        unmount(component);
      } finally {
        vi.useRealTimers();
      }
    });

    it('shares no id between repeated NB, notch and AGC copies', () => {
      const props = proxy({
        view: base(), presentation: 'repeated' as const,
        outcomes: outcomesWith({ nb: outcome('nb', 'pending', true), agc: outcome('agc', 'pending', 1) }),
        pendingNotch: 'auto' as DspNotchMode | null,
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      expectUniqueIds();
      for (const name of ['nb-a', 'nb-b']) {
        expect(slotButton(name, 'dsp-nbActive').dataset.pendingStatus).toBe('pending');
      }
      for (const name of ['notch-a', 'notch-b']) {
        const group = slot(name).querySelector('[data-testid="dsp-notchMode"]')!;
        expect(group.getAttribute('data-notch-status')).toBe('pending');
        for (const node of describedTargets(group)) {
          expect(slot(name).contains(node)).toBe(true);
        }
      }
      for (const name of ['agc-a', 'agc-b']) {
        const key = slot(name).querySelector('[data-testid="dsp-agcMode-1"]')!;
        expect(key.getAttribute('data-armed')).toBe('true');
        const describedBy = key.getAttribute('aria-describedby')!;
        expect(slot(name).contains(document.getElementById(describedBy))).toBe(true);
      }
      unmount(component);
    });

    it('gives two failed NR copies distinct ids carrying the failure text, with no waiting marker', () => {
      const props = proxy({
        view: base(), presentation: 'repeated' as const,
        outcomes: outcomesWith({ nr: outcome('nr', 'not-applied', false) }),
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      expectUniqueIds();
      for (const name of ['nr-a', 'nr-b']) {
        const root = slot(name);
        const button = slotButton(name, 'dsp-nrActive');
        expect(button.dataset.pendingStatus).toBe('confirmed');
        expect(button.getAttribute('data-outcome')).toBe('not-applied');
        // Confirmed true while the failed request was false.
        expect(button.getAttribute('aria-pressed')).toBe('true');
        expect(button.getAttribute('title')).toContain('NR was not applied by the radio.');
        const nodes = describedTargets(button);
        expect(nodes.length).toBeGreaterThan(0);
        expect(nodes.some((node) => node.textContent === 'NR was not applied by the radio.')).toBe(true);
        for (const node of nodes) expect(root.contains(node)).toBe(true);
      }
      for (const name of ['nr-compact-a', 'nr-compact-b']) {
        const button = slotButton(name, 'dsp-compact-nr');
        expect(button.getAttribute('data-outcome')).toBe('not-applied');
        expect(button.getAttribute('aria-pressed')).toBe('true');
        expect(button.getAttribute('title')).toContain('NR was not applied by the radio.');
      }
      unmount(component);
    });

    it('keeps the same key nodes when the outcome receiver changes, showing the other outcome', () => {
      const props = proxy({
        view: base(), presentation: 'repeated' as const,
        outcomes: outcomesWith({ nb: { ...outcome('nb', 'refused', true), receiver: 0 } }),
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      const normal = slotButton('nb-a', 'dsp-nbActive');
      const compact = slotButton('nb-compact-a', 'dsp-compact-nb');
      expect(normal.getAttribute('data-outcome')).toBe('refused');
      props.outcomes = outcomesWith({ nb: { ...outcome('nb', 'pending', true), receiver: 1 } });
      flushSync();
      expect(slotButton('nb-a', 'dsp-nbActive')).toBe(normal);
      expect(slotButton('nb-compact-a', 'dsp-compact-nb')).toBe(compact);
      expect(normal.getAttribute('data-outcome')).toBe('pending');
      expect(normal.dataset.pendingStatus).toBe('pending');
      unmount(component);
    });

    it('combines the unavailable reason and the failure text without repeating an id', () => {
      const view = base();
      view.dsp!.nbActive = { reading: { status: 'unknown' },
        availability: { structural: true, operational: false, message: 'The provider refused this receiver NB state.' } };
      const component = mount(DspInstrumentHostFixture, { target, props: {
        view, presentation: 'repeated' as const,
        outcomes: outcomesWith({ nb: outcome('nb', 'refused', true) }),
      } });
      flushSync();
      expectUniqueIds();
      const button = slotButton('nb-a', 'dsp-nbActive');
      expect(button.disabled).toBe(true);
      const ids = (button.getAttribute('aria-describedby') ?? '').split(' ').filter(Boolean);
      expect(new Set(ids).size).toBe(ids.length);
      expect(ids).toHaveLength(2);
      const texts = ids.map((id) => document.getElementById(id)!).map((node) => node.textContent);
      expect(texts).toContain('The provider refused this receiver NB state.');
      expect(texts).toContain('The radio refused NB.');
      expect(button.getAttribute('title')).toContain('The provider refused this receiver NB state.');
      expect(button.getAttribute('title')).toContain('The radio refused NB.');
      unmount(component);
    });
  });

  describe('MOR-7250 — NB/NR/AGC show the command outcome', () => {
    // Fixture readings the table asserts against: nrActive known true,
    // nbActive known false, agcMode known 2. Every requested value below
    // differs from its reading, while waiting and after failure alike.
    const REQUESTED = { nb: true, nr: false, agc: 1 } as const;
    const PHASES = ['queued', 'pending', 'idle', 'refused', 'not-applied', 'no-answer'] as const;
    const FAILURE_TEXT: Record<'nb' | 'nr' | 'agc', Record<string, string>> = {
      nb: {
        refused: 'The radio refused NB.',
        'not-applied': 'NB was not applied by the radio.',
        'no-answer': 'No answer from the radio about NB.',
      },
      nr: {
        refused: 'The radio refused NR.',
        'not-applied': 'NR was not applied by the radio.',
        'no-answer': 'No answer from the radio about NR.',
      },
      agc: {
        refused: 'The radio refused AGC.',
        'not-applied': 'AGC was not applied by the radio.',
        'no-answer': 'No answer from the radio about AGC.',
      },
    };
    const normalTestid = { nb: 'dsp-nbActive', nr: 'dsp-nrActive' } as const;
    const compactTestid = { nb: 'dsp-compact-nb', nr: 'dsp-compact-nr' } as const;
    const pressedOf = { nb: 'false', nr: 'true' } as const;
    const forControl = (control: 'nb' | 'nr', phase: ControlOutcomePhase): DspControlOutcomes =>
      control === 'nb'
        ? outcomesWith({ nb: outcome('nb', phase, REQUESTED.nb) })
        : outcomesWith({ nr: outcome('nr', phase, REQUESTED.nr) });
    const isWaiting = (phase: string): boolean => phase === 'queued' || phase === 'pending';
    const isFailed = (phase: string): boolean =>
      phase === 'refused' || phase === 'not-applied' || phase === 'no-answer';

    it.each(PHASES)('normal and compact keys read %s alike, pressed from the confirmed reading', (phase) => {
      for (const control of ['nb', 'nr'] as const) {
        const component = mount(DspInstrumentHostFixture, { target, props: {
          view: base(), presentation: 'repeated' as const, outcomes: forControl(control, phase),
        } });
        flushSync();
        for (const testid of [normalTestid[control], compactTestid[control]]) {
          const button = target.querySelector(`[data-testid="${testid}"]`)!;
          expect(button.getAttribute('data-outcome')).toBe(phase);
          expect(button.getAttribute('data-pending-status')).toBe(isWaiting(phase) ? 'pending' : 'confirmed');
          expect(button.getAttribute('aria-pressed')).toBe(pressedOf[control]);
        }
        unmount(component);
        target.innerHTML = '';
      }
    });

    it.each(PHASES)('the AGC key for the requested mode reads %s with the confirmed selection untouched', (phase) => {
      const component = mount(DspInstrumentHostFixture, { target, props: {
        view: base(), presentation: 'independent' as const,
        outcomes: outcomesWith({ agc: outcome('agc', phase, REQUESTED.agc) }),
      } });
      flushSync();
      const requested = target.querySelector('[data-testid="dsp-agcMode-1"]')!;
      const confirmed = target.querySelector('[data-testid="dsp-agcMode-2"]')!;
      expect(requested.getAttribute('data-outcome')).toBe(phase);
      expect(confirmed.getAttribute('aria-checked')).toBe('true');
      expect(requested.getAttribute('aria-checked')).toBe('false');
      if (isWaiting(phase)) {
        expect(requested.getAttribute('data-armed')).toBe('true');
        expect(document.getElementById(requested.getAttribute('aria-describedby')!)?.textContent)
          .toBe('Pending, not yet confirmed');
        expect(requested.getAttribute('title')).not.toContain('was not applied');
      } else if (isFailed(phase)) {
        expect(requested.getAttribute('data-armed')).toBeNull();
        expect(document.getElementById(requested.getAttribute('aria-describedby')!)?.textContent)
          .toBe(FAILURE_TEXT.agc[phase]);
        expect(requested.getAttribute('title')).toContain(FAILURE_TEXT.agc[phase]);
        expect(confirmed.getAttribute('data-armed')).toBeNull();
      } else {
        expect(requested.hasAttribute('aria-describedby')).toBe(false);
        expect(requested.getAttribute('data-armed')).toBeNull();
      }
      unmount(component);
      target.innerHTML = '';
    });

    it.each(PHASES)('a waiting key is announced, a failed key carries its failure text (%s)', (phase) => {
      if (phase === 'idle') return;
      for (const control of ['nb', 'nr'] as const) {
        const component = mount(DspInstrumentHostFixture, { target, props: {
          view: base(), presentation: 'independent' as const, outcomes: forControl(control, phase),
        } });
        flushSync();
        const button = target.querySelector(`[data-testid="${normalTestid[control]}"]`)!;
        const describedBy = button.getAttribute('aria-describedby')!;
        const expected = isWaiting(phase) ? 'Pending, not yet confirmed' : FAILURE_TEXT[control][phase];
        expect(document.getElementById(describedBy)?.textContent).toBe(expected);
        if (isFailed(phase)) {
          expect(button.getAttribute('title')).toContain(expected);
        } else {
          expect(button.getAttribute('title')).not.toContain('was not applied');
          expect(button.getAttribute('title')).not.toContain('No answer');
          expect(button.getAttribute('title')).not.toContain('refused');
        }
        unmount(component);
        target.innerHTML = '';
      }
    });

    it('null outcomes mean no waiting and no failure', () => {
      const component = mount(DspInstrumentHostFixture, { target, props: {
        view: base(), presentation: 'independent' as const, outcomes: null,
      } });
      flushSync();
      expect(target.querySelector('[data-testid="dsp-nbActive"]')!.getAttribute('data-outcome')).toBe('idle');
      expect(target.querySelector<HTMLElement>('[data-testid="dsp-nrActive"]')!.dataset.pendingStatus).toBe('confirmed');
      expect(target.querySelector('[data-testid="dsp-agcMode-1"]')!.getAttribute('data-outcome')).toBe('idle');
      expect(target.querySelector('.sr-only')).toBeNull();
      unmount(component);
    });

    it('no view means no keys, no waiting and no failure', () => {
      const component = mount(DspInstrumentHostFixture, { target, props: {
        view: null as unknown as RadioViewModel, presentation: 'independent' as const,
        outcomes: outcomesWith({ nb: outcome('nb', 'refused', true) }),
      } });
      flushSync();
      expect(target.querySelectorAll('button')).toHaveLength(0);
      expect(target.textContent).not.toContain('refused');
      unmount(component);
    });

    it('an external NR key keeps its confirmed state, one press and no failure text in every phase', () => {
      for (const phase of PHASES) {
        const onToggle = vi.fn();
        const component = mount(DspInstrumentHostFixture, { target, props: {
          view: base(), presentation: 'independent' as const,
          finiteAppearance: appearance, rendererContext: createFiniteRendererContext(),
          outcomes: outcomesWith({ nr: outcome('nr', phase, false) }), onToggle,
        } });
        flushSync();
        const external = target.querySelector('[data-testid="external-NR"]')!;
        expect(external.getAttribute('aria-pressed')).toBe('true');
        (external as HTMLButtonElement).click();
        expect(onToggle).toHaveBeenCalledExactlyOnceWith('nrActive', false);
        expect(target.textContent).not.toContain('was not applied');
        expect(target.textContent).not.toContain('No answer');
        expect(target.textContent).not.toContain('refused');
        unmount(component);
        target.innerHTML = '';
        resetRetainedInvocations();
      }
    });

    it('one press on the NB key gives one callback in every phase', () => {
      for (const phase of PHASES) {
        const onToggle = vi.fn();
        const component = mount(DspInstrumentHostFixture, { target, props: {
          view: base(), presentation: 'independent' as const,
          outcomes: outcomesWith({ nb: outcome('nb', phase, true) }), onToggle,
        } });
        flushSync();
        (target.querySelector('[data-testid="dsp-nbActive"]') as HTMLButtonElement).click();
        expect(onToggle).toHaveBeenCalledExactlyOnceWith('nbActive', true);
        unmount(component);
        target.innerHTML = '';
      }
    });

    it('one press on the requested AGC key gives one callback in every phase', () => {
      for (const phase of PHASES) {
        const onAgcModeChange = vi.fn();
        const component = mount(DspInstrumentHostFixture, { target, props: {
          view: base(), presentation: 'independent' as const,
          outcomes: outcomesWith({ agc: outcome('agc', phase, 1) }), onAgcModeChange,
        } });
        flushSync();
        (target.querySelector('[data-testid="dsp-agcMode-1"]') as HTMLButtonElement).click();
        expect(onAgcModeChange).toHaveBeenCalledExactlyOnceWith(1);
        unmount(component);
        target.innerHTML = '';
      }
    });
  });

  it('does not select an offered choice for out-of-list or unknown truth', () => {
    const onAgcModeChange = vi.fn(), onNotchModeChange = vi.fn();
    let view = field(base(), 'agcMode', { status: 'known', value: 99 });
    view = field(view, 'notchMode', { status: 'unknown' });
    const component = mount(DspInstrumentHostFixture, { target, props: {
      view, presentation: 'independent', finiteAppearance: appearance,
      rendererContext: createFiniteRendererContext(), onAgcModeChange, onNotchModeChange,
    } });
    flushSync();
    const agc = target.querySelector('[data-testid="external-AGC mode"]')!;
    expect(agc.getAttribute('data-reading')).toBe('99');
    expect(agc.querySelector('[aria-checked="true"]')).toBeNull();
    const notch = target.querySelector('[data-testid="external-Notch mode"]')!;
    expect(notch.getAttribute('data-reading')).toBe('unknown');
    expect(notch.querySelectorAll('button:disabled')).toHaveLength(3);
    (agc.querySelector('button') as HTMLButtonElement).click();
    expect(onAgcModeChange).toHaveBeenCalledExactlyOnceWith(1);
    expect(onNotchModeChange).not.toHaveBeenCalled();
    unmount(component);
  });
});

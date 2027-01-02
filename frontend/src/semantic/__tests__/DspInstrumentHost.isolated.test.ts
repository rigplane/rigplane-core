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
import { topologyFixtures, withDsp } from '../fixtures/topologies';
import DspInstrumentHostFixture from './fixtures/DspInstrumentHostFixture.svelte';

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
      pendingNr: false, onToggle,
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
        view: base(), presentation: 'repeated' as const, pendingNr: true as boolean | null,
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
        pendingNr: true as boolean | null, onToggle,
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      const normal = slotButton('nr-a', 'dsp-nrActive');
      const compact = slotButton('nr-compact-a', 'dsp-compact-nr');
      expect(normal.dataset.pendingStatus).toBe('pending');
      expect(compact.dataset.pendingStatus).toBe('pending');
      props.pendingNr = null;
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
        view: base(), presentation: 'repeated' as const, pendingNr: true as boolean | null,
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      const buttons = [slotButton('nr-a', 'dsp-nrActive'), slotButton('nr-b', 'dsp-nrActive')];
      expect(buttons.map((button) => button.dataset.pendingStatus)).toEqual(['pending', 'pending']);
      props.pendingNr = null;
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
        pendingNr: null as boolean | null, onToggle,
      });
      const component = mount(DspInstrumentHostFixture, { target, props });
      flushSync();
      const first = slotButton('nr-a', 'dsp-nrActive');
      const second = slotButton('nr-b', 'dsp-nrActive');
      first.focus();
      first.click();
      expect(onToggle).toHaveBeenCalledTimes(1);
      props.pendingNr = true;
      flushSync();
      expect(document.activeElement).toBe(first);
      props.pendingNr = null;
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
        pendingNb: true as boolean | null,
        pendingNotch: 'auto' as DspNotchMode | null,
        pendingAgcMode: 1 as number | null,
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

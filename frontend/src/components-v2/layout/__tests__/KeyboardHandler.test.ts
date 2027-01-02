import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { writable, fromStore } from 'svelte/store';
import type { RadioViewModel } from '../../../semantic/radio-view-model';

import KeyboardHandler from '../KeyboardHandler.svelte';
import {
  ALT_HINTS_DELAY_MS,
  answerFrequencyDigits,
  resolveSequenceContinuation,
  resolveSequenceStarts,
  type KeyboardConfig,
  type KeyboardActionConfig,
} from '../keyboard-map';
import VfoSurface, { type VfoSelection } from '../../../semantic/VfoSurface.svelte';
import FrequencyDisplayInteractive from '../../../primitives/frequency/FrequencyDisplayInteractive.svelte';
import {
  resetLocalExtensionKeyboardScope, setLocalExtensionKeyboardScope,
} from '$lib/local-extensions/keyboard-scope';
import ValueControl from '../../controls/value-control/ValueControl.svelte';
import SegmentedButton from '../../controls/SegmentedButton.svelte';
import AttenuatorControl from '../../controls/AttenuatorControl.svelte';
import ActiveReceiverToggle from '../../vfo/ActiveReceiverToggle.svelte';
import { wheelControl } from '../../controls/value-control/wheel-control';
import { topologyFixtures } from '../../../semantic/fixtures/topologies';

describe('KeyboardHandler', () => {
  let components: ReturnType<typeof mount>[] = [];

  function mountHandler(props: Partial<{
    config: KeyboardConfig;
    onAction: (action: KeyboardActionConfig) => void;
    enabled: boolean;
  }> = {}) {
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(KeyboardHandler, {
      target,
      props: {
        config: props.config,
        onAction: props.onAction ?? vi.fn(),
        enabled: props.enabled ?? true,
      },
    });
    flushSync();
    components.push(component);
    return target;
  }

  const config: KeyboardConfig = {
    leaderKey: 'g',
    leaderTimeoutMs: 1000,
    altHints: true,
    helpTitle: 'Test Keyboard Help',
    bindings: [
      {
        id: 'tune-up',
        section: 'Tuning',
        label: 'Tune Up',
        sequence: ['ArrowUp'],
        action: 'tune',
        repeatable: true,
        params: { direction: 'up', fine: false },
      },
      {
        id: 'help',
        section: 'System',
        label: 'Show help',
        sequence: ['?'],
        action: 'toggle_help',
      },
      {
        id: 'focus-vfo',
        section: 'Focus',
        label: 'Focus VFO',
        sequence: ['g', 'v'],
        action: 'focus_target',
        params: { target: 'vfo' },
      },
    ],
  };

  beforeEach(() => {
    components = [];
    document.body.removeAttribute('data-shortcut-hints');
  });

  afterEach(() => {
    components.forEach((component) => unmount(component));
    document.body.innerHTML = '';
    document.body.removeAttribute('data-shortcut-hints');
    vi.useRealTimers();
  });

  it('dispatches a configured single-key action', () => {
    const onAction = vi.fn();
    mountHandler({ config, onAction });

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp' }));

    expect(onAction).toHaveBeenCalledWith(
      expect.objectContaining({ action: 'tune', params: { direction: 'up', fine: false } }),
    );
  });

  it('ignores held v repeats and keeps dispatching repeatable tuning', () => {
    const onAction = vi.fn();
    mountHandler({ config: { ...config, bindings: [
      ...config.bindings,
      { id: 'vm', section: 'VFO', label: 'Toggle V/M', sequence: ['v'],
        action: 'toggle_tuning_source', repeatable: false },
    ] }, onAction });

    for (const key of ['v', 'ArrowUp']) {
      for (const repeat of [false, true, true]) {
        window.dispatchEvent(new KeyboardEvent('keydown', { key, repeat }));
      }
    }

    expect(onAction.mock.calls.map(([action]) => action.action)).toEqual([
      'toggle_tuning_source', 'tune', 'tune', 'tune',
    ]);
  });

  describe('retained inert frequency readouts (MOR-2364)', () => {
    const bindings: KeyboardConfig = { ...config, bindings: [
      ...config.bindings,
      ...['ArrowDown', 'PageUp', 'PageDown', 'j'].map((key) => ({
        id: key, section: 'Tuning', sequence: [key], action: 'tune',
      })),
      { id: 'leader-tune', section: 'Tuning', sequence: ['g', 't'], action: 'tune' },
      { id: 'leader-band', section: 'Tuning', sequence: ['g', 'b'], action: 'band_select' },
      { id: 'band-digit', section: 'Bands', sequence: ['7'], action: 'band_select' },
      { id: 'band-letter', section: 'Bands', sequence: ['b'], action: 'band_select' },
      { id: 'stop', section: 'Safety', sequence: ['Escape'], action: 'scan_stop' },
      { id: 'leader-stop', section: 'Safety', sequence: ['g', 's'], action: 'scan_stop' },
    ] };
    function harness(initial: 'current' | 'null' | 'disabled' = 'current') {
      const base = topologyFixtures['1/single'];
      const current: RadioViewModel = { ...base, vfos: base.vfos.map((vfo) => ({ ...vfo, display: {
        frequencyHz: { state: 'current', value: vfo.frequencyHz! },
        mode: { state: 'current', value: 'USB' }, filter: { state: 'current', value: 'FIL1' },
      } })) };
      const initialView = initial === 'null' ? { ...current, vfos: current.vfos.map((vfo) => ({ ...vfo, frequencyHz: null })) } : current;
      const state = writable({ viewModel: initialView, disabled: initial === 'disabled' });
      const live = fromStore(state);
      const target = document.createElement('div'); document.body.appendChild(target);
      const onTuneFrequency = vi.fn(); const onAction = vi.fn(); const onFrequencyDigit = vi.fn();
      components.push(mount(VfoSurface, { target, props: { onTuneFrequency, onFrequencyDigit,
        get viewModel() { return live.current.viewModel; }, get disabled() { return live.current.disabled; },
      } }));
      const handler = mountHandler({ config: bindings, onAction });
      flushSync(); const frequency = target.querySelector<HTMLElement>('.freq')!; frequency.focus();
      function set(kind: 'current' | 'null' | 'ancestor-stale' | 'disabled') {
        state.set({ disabled: kind === 'disabled', viewModel: { ...current, vfos: current.vfos.map((vfo) => ({ ...vfo,
          frequencyHz: kind === 'null' ? null : vfo.frequencyHz,
          display: { ...vfo.display!, frequencyHz: { state: kind === 'current' || kind === 'disabled' ? 'current' : 'stale', value: vfo.frequencyHz! } },
        })) } }); flushSync();
      }
      const key = (key: string, flags: KeyboardEventInit = {}) => {
        const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...flags });
        frequency.dispatchEvent(event); flushSync(); return event;
      };
      return { set, key, frequency, onFrequencyDigit, onAction, onTuneFrequency, handler };
    }
    it.each(['null', 'disabled'] as const)('blocks direct and leader tuning and bands while %s, and hands digits to the dialog opener', (kind) => {
      const h = harness(); h.set(kind);
      expect(document.activeElement).toBe(h.frequency);
      for (const key of ['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'j', 'b', '7']) h.key(key);
      for (const suffix of ['t', 'b', '7']) { h.key('g'); h.key(suffix); }
      expect(h.onAction).not.toHaveBeenCalled(); expect(h.onTuneFrequency).not.toHaveBeenCalled();
      // MOR-7237: the opener decides, and says why when it refuses.
      expect(h.onFrequencyDigit).toHaveBeenCalledTimes(2); expect(document.activeElement).toBe(h.frequency);
      expect(h.handler.querySelector('.keyboard-leader-pill')).toBeNull();
      h.set('current'); h.key('ArrowUp');
      expect(h.onAction).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ action: 'tune' }));
      h.key('7'); expect(h.onFrequencyDigit).toHaveBeenCalledTimes(3); expect(h.onAction).toHaveBeenCalledOnce();
    });
    // MOR-2425/R29+R40: 'ancestor-stale' left the inert set.
    it('routes direct and leader tuning while ancestor-stale', () => {
      const h = harness(); h.set('ancestor-stale');
      h.key('ArrowUp');
      expect(h.onAction).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ action: 'tune' }));
      h.key('g'); h.key('t');
      expect(h.onAction).toHaveBeenCalledTimes(2);
    });

    it('checks a leader continuation against the current inert state', () => {
      const h = harness(); h.key('g'); h.set('null'); h.key('t');
      expect(h.onAction).not.toHaveBeenCalled(); expect(h.handler.querySelector('.keyboard-leader-pill')).toBeNull();
      h.set('current'); h.key('g'); h.key('t');
      expect(h.onAction).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ action: 'tune' }));
    });
    it.each(['null', 'disabled'] as const)('cannot arm a tuning leader from an initially %s readout', (initial) => {
      const h = harness(initial); h.key('ArrowUp'); h.key('7'); h.key('g');
      h.set('current'); h.key('t');
      expect(h.onAction).not.toHaveBeenCalled();
      h.key('g'); h.key('t');
      expect(h.onAction).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ action: 'tune' }));
    });
    it('preserves Tab, native modifiers, stop/help and shortcuts outside an inert readout', () => {
      const h = harness(); h.set('ancestor-stale');
      h.key('g'); expect(h.key('Tab').defaultPrevented).toBe(false);
      expect(h.handler.querySelector('.keyboard-leader-pill')).toBeNull();
      for (const flags of [{ ctrlKey: true }, { metaKey: true }, { altKey: true }]) {
        expect(h.key('7', flags).defaultPrevented).toBe(false);
        expect(h.key('ArrowUp', flags).defaultPrevented).toBe(false);
      }
      h.key('Escape'); h.key('g'); h.key('s');
      expect(h.onAction.mock.calls.map(([action]) => action.action)).toEqual(['scan_stop', 'scan_stop']);
      h.key('?'); expect(h.handler.querySelector('[role="dialog"]')).not.toBeNull();
      h.onAction.mockClear(); h.frequency.blur();
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp' }));
      window.dispatchEvent(new KeyboardEvent('keydown', { key: '7' }));
      expect(h.onAction.mock.calls.map(([action]) => action.action)).toEqual(['tune', 'band_select']);
      expect(h.onFrequencyDigit).not.toHaveBeenCalled();
    });
  });

  // MOR-2512 §2 — with a digit selected on the frequency readout, one
  // ArrowUp press was handled twice: the readout stepped the digit AND the
  // global binding fired, because the readout declared no arrow ownership.
  // The readout now declares data-owns-arrows="vertical" on its root ONLY
  // while a digit is selected, so the global layer yields exactly then and
  // keeps firing with no digit selected (MOR-2364's no-digit pins above).
  describe('frequency readout owns ArrowUp only while a digit is selected (MOR-2512)', () => {
    const stepConfig: KeyboardConfig = {
      ...config,
      bindings: [
        {
          id: 'step-up',
          section: 'Tuning',
          label: 'Increase tuning step',
          sequence: ['ArrowUp'],
          action: 'adjust_tuning_step',
          params: { direction: 'up' },
        },
      ],
    };

    /** Real semantic VfoSurface mount with a live, non-inert readout —
     * the MOR-2364 harness shape, minus its inert-state machinery. */
    function mountReadoutHarness() {
      const base = topologyFixtures['1/single'];
      const current: RadioViewModel = { ...base, vfos: base.vfos.map((vfo) => ({ ...vfo, display: {
        frequencyHz: { state: 'current', value: vfo.frequencyHz! },
        mode: { state: 'current', value: 'USB' }, filter: { state: 'current', value: 'FIL1' },
      } })) };
      const target = document.createElement('div');
      document.body.appendChild(target);
      const onTuneFrequency = vi.fn();
      const onAction = vi.fn();
      components.push(mount(VfoSurface, { target, props: { viewModel: current, onTuneFrequency } }));
      mountHandler({ config: stepConfig, onAction });
      flushSync();
      const frequency = target.querySelector<HTMLElement>('.freq')!;
      frequency.focus();
      return { frequency, onAction, onTuneFrequency };
    }

    it('fires adjust_tuning_step with no digit selected, and yields to the readout once a digit is selected', () => {
      const h = mountReadoutHarness();
      expect(document.activeElement).toBe(h.frequency);
      expect(h.frequency.hasAttribute('data-owns-arrows')).toBe(false);

      h.frequency.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }));
      flushSync();
      expect(h.onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'adjust_tuning_step', params: { direction: 'up' } }),
      );

      const digits = h.frequency.querySelectorAll<HTMLElement>('.digit');
      digits[digits.length - 1].dispatchEvent(new MouseEvent('click', { bubbles: true }));
      flushSync();
      expect(h.frequency.getAttribute('data-owns-arrows')).toBe('vertical');

      h.frequency.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }));
      flushSync();
      expect(h.onAction).toHaveBeenCalledTimes(1);
      expect(h.onTuneFrequency).toHaveBeenCalledExactlyOnceWith('MAIN', 14_195_001);
    });
  });

  // MOR-2514 — the release half of the MOR-2512 ownership contract:
  // Escape while a digit is selected ends the selection and is consumed
  // (the global Escape binding must not also fire), and afterwards a
  // bare ArrowUp reaches the global map again. The hint title is pinned
  // as the en-US literal resolved through the real VfoSurface -> t()
  // chain, never as t(key).
  describe('Escape releases the selected digit and restores global ArrowUp (MOR-2514)', () => {
    const releaseConfig: KeyboardConfig = {
      ...config,
      bindings: [
        {
          id: 'step-up',
          section: 'Tuning',
          label: 'Increase tuning step',
          sequence: ['ArrowUp'],
          action: 'adjust_tuning_step',
          params: { direction: 'up' },
        },
        { id: 'stop', section: 'Safety', label: 'Stop scan', sequence: ['Escape'], action: 'scan_stop' },
      ],
    };

    function mountReleaseHarness() {
      const base = topologyFixtures['1/single'];
      const current: RadioViewModel = { ...base, vfos: base.vfos.map((vfo) => ({ ...vfo, display: {
        frequencyHz: { state: 'current', value: vfo.frequencyHz! },
        mode: { state: 'current', value: 'USB' }, filter: { state: 'current', value: 'FIL1' },
      } })) };
      const target = document.createElement('div');
      document.body.appendChild(target);
      const onTuneFrequency = vi.fn();
      const onAction = vi.fn();
      components.push(mount(VfoSurface, { target, props: { viewModel: current, onTuneFrequency } }));
      mountHandler({ config: releaseConfig, onAction });
      flushSync();
      const frequency = target.querySelector<HTMLElement>('.freq')!;
      frequency.focus();
      return { frequency, onAction, onTuneFrequency };
    }

    it('consumes Escape while selected, then returns bare ArrowUp to adjust_tuning_step', () => {
      const h = mountReleaseHarness();
      expect(h.frequency.hasAttribute('data-owns-arrows')).toBe(false);

      h.frequency.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }));
      flushSync();
      expect(h.onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'adjust_tuning_step', params: { direction: 'up' } }),
      );

      const lastDigit = h.frequency.querySelectorAll<HTMLElement>('.digit');
      const oneHzDigit = lastDigit[lastDigit.length - 1];
      oneHzDigit.dispatchEvent(new MouseEvent('click', { bubbles: true }));
      flushSync();
      expect(h.frequency.getAttribute('data-owns-arrows')).toBe('vertical');
      expect(oneHzDigit.getAttribute('title')).toBe('Esc or click away to deselect');

      h.frequency.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }));
      flushSync();
      expect(h.onAction).toHaveBeenCalledTimes(1);
      expect(h.onTuneFrequency).toHaveBeenCalledExactlyOnceWith('MAIN', 14_195_001);

      const escape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
      h.frequency.dispatchEvent(escape);
      flushSync();
      expect(escape.defaultPrevented).toBe(true);
      expect(h.onAction).toHaveBeenCalledTimes(1);
      expect(h.frequency.hasAttribute('data-owns-arrows')).toBe(false);

      h.frequency.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }));
      flushSync();
      expect(h.onAction).toHaveBeenCalledTimes(2);
      expect(h.onAction).toHaveBeenLastCalledWith(
        expect.objectContaining({ action: 'adjust_tuning_step', params: { direction: 'up' } }),
      );
    });
  });

  // MOR-2507 — bench-observed on IC-7610/IC-7300: with the AF volume slider
  // focused, one arrow press was handled twice — the slider moved AND the
  // global tuning shortcut fired. A widget that consumes arrow keys declares
  // it on its focusable element via data-owns-arrows (axis token
  // horizontal/vertical/both, plus "shift" for deliberate Shift gestures);
  // the global handler yields exactly those keys: a bare role is not
  // evidence of consumption, and modified arrows (the Alt/Option+Arrow
  // volume and gain bindings from rigs/_keyboard-default.toml, MOR-2515)
  // stay global.
  describe('focused widget arrow ownership via data-owns-arrows (MOR-2507)', () => {
    const arrowConfig: KeyboardConfig = {
      ...config,
      bindings: [
        ...config.bindings,
        {
          id: 'tune-right',
          section: 'Tuning',
          label: 'Tune Right',
          sequence: ['ArrowRight'],
          action: 'tune',
          repeatable: true,
          params: { direction: 'up', fine: false },
        },
        {
          id: 'tune-left',
          section: 'Tuning',
          label: 'Tune Left',
          sequence: ['ArrowLeft'],
          action: 'tune',
          repeatable: true,
          params: { direction: 'down', fine: false },
        },
        {
          id: 'af-level-up',
          section: 'Audio',
          label: 'AF level up',
          sequence: ['ArrowUp'],
          modifiers: ['CTRL'],
          action: 'adjust_af_level',
          repeatable: true,
          params: { delta: 5 },
        },
        {
          id: 'rf-gain-up',
          section: 'RF',
          label: 'RF gain up',
          sequence: ['ArrowUp'],
          modifiers: ['CTRL', 'SHIFT'],
          action: 'adjust_rf_gain',
          repeatable: true,
          params: { delta: 5 },
        },
        {
          id: 'band-7',
          section: 'Bands',
          label: 'Select band 7',
          sequence: ['7'],
          action: 'band_select',
          params: { index: 7 },
        },
      ],
    };

    /** Dispatches on the focused element, as a real keypress would target it. */
    function press(key: string, flags: KeyboardEventInit = {}): KeyboardEvent {
      const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...flags });
      document.activeElement!.dispatchEvent(event);
      return event;
    }

    function appendFocusedOwner(declared: string, attrs: Record<string, string> = {}): HTMLElement {
      const el = document.createElement('div');
      el.setAttribute('data-owns-arrows', declared);
      for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, value);
      el.tabIndex = 0;
      document.body.appendChild(el);
      el.focus();
      expect(document.activeElement).toBe(el);
      return el;
    }

    /** The real shared value-control mount: focusable [role="slider"] that
     * consumes all four arrows (Shift = fine step). */
    function mountFocusedHBar(): HTMLElement {
      const target = document.createElement('div');
      document.body.appendChild(target);
      components.push(mount(ValueControl, {
        target,
        props: {
          value: 5, min: 0, max: 10, step: 1, renderer: 'hbar',
          label: 'AF', onChange: vi.fn(),
        },
      }));
      flushSync();
      const slider = target.querySelector<HTMLElement>('[role="slider"]')!;
      slider.focus();
      expect(document.activeElement).toBe(slider);
      return slider;
    }

    it('a real hbar value control owns its arrows', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });

      mountFocusedHBar();
      press('ArrowUp');
      press('ArrowRight');

      expect(onAction).not.toHaveBeenCalled();
    });

    it('a non-editable value control claims nothing: arrows keep tuning (RadioLayout focuses it programmatically)', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      const target = document.createElement('div');
      document.body.appendChild(target);
      components.push(mount(ValueControl, {
        target,
        props: {
          value: 5, min: 0, max: 10, step: 1, renderer: 'hbar', disabled: true,
          label: 'AF', onChange: vi.fn(),
        },
      }));
      flushSync();
      const slider = target.querySelector<HTMLElement>('[role="slider"]')!;
      slider.focus();
      expect(document.activeElement).toBe(slider);

      press('ArrowUp');

      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'tune', params: { direction: 'up', fine: false } }),
      );
      expect(slider.getAttribute('aria-valuenow')).toBe('5');
    });

    it('modified arrows on an owning widget stay global (Ctrl/Ctrl+Shift+ArrowUp bindings)', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });

      mountFocusedHBar();
      press('ArrowUp', { ctrlKey: true });
      press('ArrowUp', { ctrlKey: true, shiftKey: true });

      expect(onAction).toHaveBeenCalledTimes(2);
      expect(onAction).toHaveBeenNthCalledWith(1,
        expect.objectContaining({ action: 'adjust_af_level', params: { delta: 5 } }));
      expect(onAction).toHaveBeenNthCalledWith(2,
        expect.objectContaining({ action: 'adjust_rf_gain', params: { delta: 5 } }));
    });

    // MOR-2515 — the shipped defaults bind AF/RF to Alt/Option+Arrow; the
    // literal default chord gets the same composition pin the Ctrl class
    // case above carries: global action fires once, slider does not step.
    it('Alt+ArrowUp on an owning widget fires the global binding once and the slider does not step (MOR-2515 default chord)', () => {
      const altDefaultConfig: KeyboardConfig = {
        ...arrowConfig,
        bindings: [
          ...arrowConfig.bindings,
          {
            id: 'af-level-up-alt',
            section: 'Levels',
            label: 'AF gain up',
            sequence: ['ArrowUp'],
            modifiers: ['ALT'],
            action: 'adjust_af_level',
            repeatable: true,
            params: { delta: 5 },
          },
        ],
      };
      const onAction = vi.fn();
      mountHandler({ config: altDefaultConfig, onAction });

      const slider = mountFocusedHBar();
      press('ArrowUp', { altKey: true });

      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'adjust_af_level', params: { delta: 5 } }));
      expect(slider.getAttribute('aria-valuenow')).toBe('5');
    });

    it('a plain role="radio" button without the hook (real AttenuatorControl) still tunes', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      const target = document.createElement('div');
      document.body.appendChild(target);
      components.push(mount(AttenuatorControl, {
        target,
        props: { values: [0, 10, 20], selected: 0, onchange: vi.fn() },
      }));
      flushSync();
      const radio = target.querySelector<HTMLElement>('[role="radio"]')!;
      radio.focus();
      expect(document.activeElement).toBe(radio);

      press('ArrowUp');

      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'tune', params: { direction: 'up', fine: false } }),
      );
    });

    it('bare roles are not owners: role=slider/radiogroup/separator without the hook still tune', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });

      for (const role of ['slider', 'radiogroup', 'separator']) {
        const el = document.createElement('div');
        el.setAttribute('role', role);
        el.tabIndex = 0;
        document.body.appendChild(el);
        el.focus();
        press('ArrowUp');
        el.remove();
      }

      expect(onAction).toHaveBeenCalledTimes(3);
    });

    it('the real segmented control owns its arrows', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      const target = document.createElement('div');
      document.body.appendChild(target);
      components.push(mount(SegmentedButton, {
        target,
        props: {
          options: [{ value: 'lsb', label: 'LSB' }, { value: 'usb', label: 'USB' }],
          selected: 'lsb',
          onchange: vi.fn(),
        },
      }));
      flushSync();
      const group = target.querySelector<HTMLElement>('[role="radiogroup"]')!;
      group.focus();
      expect(document.activeElement).toBe(group);

      press('ArrowRight');

      expect(onAction).not.toHaveBeenCalled();
    });

    it('the real active-receiver toggle owns its arrows', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      const target = document.createElement('div');
      document.body.appendChild(target);
      components.push(mount(ActiveReceiverToggle, {
        target,
        props: { active: 'MAIN', onChange: vi.fn() },
      }));
      flushSync();
      const radio = target.querySelector<HTMLElement>('[role="radio"]')!;
      radio.focus();
      expect(document.activeElement).toBe(radio);

      press('ArrowLeft');

      expect(onAction).not.toHaveBeenCalled();
    });

    it('a vertical-only owner (splitter shape) yields Up/Down but keeps Left/Right global', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      appendFocusedOwner('vertical', { role: 'separator' });

      press('ArrowUp');
      expect(onAction).not.toHaveBeenCalled();

      press('ArrowLeft');
      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'tune', params: { direction: 'down', fine: false } }),
      );
    });

    it('a focused child inside an owning container is still owned', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      const owner = document.createElement('div');
      owner.setAttribute('data-owns-arrows', 'both');
      const child = document.createElement('div');
      child.tabIndex = 0;
      owner.appendChild(child);
      document.body.appendChild(owner);
      child.focus();
      expect(document.activeElement).toBe(child);

      press('ArrowUp');

      expect(onAction).not.toHaveBeenCalled();
    });

    it('an arrow dispatched on window with an owning widget focused does not tune (activeElement, not event.target)', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      appendFocusedOwner('both');

      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }));

      expect(onAction).not.toHaveBeenCalled();
    });

    it('a role="button" element without the hook still tunes', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      const el = document.createElement('div');
      el.setAttribute('role', 'button');
      el.tabIndex = 0;
      document.body.appendChild(el);
      el.focus();

      press('ArrowUp');

      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'tune', params: { direction: 'up', fine: false } }),
      );
    });

    it('does not dispatch the tuning shortcut when a native range input is focused', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      const range = document.createElement('input');
      range.type = 'range';
      document.body.appendChild(range);
      range.focus();
      expect(document.activeElement).toBe(range);

      range.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }));

      expect(onAction).not.toHaveBeenCalled();
    });

    // MOR-2515 — on macOS Option+Arrow inside a focused text input is word
    // navigation; the global map must keep skipping editable targets for a
    // modified arrow, not just bare ones, so the browser keeps the gesture.
    it('does not dispatch the Alt+ArrowUp default when a text input is focused (word navigation)', () => {
      const onAction = vi.fn();
      mountHandler({
        config: {
          ...arrowConfig,
          bindings: [
            ...arrowConfig.bindings,
            {
              id: 'af-level-up-alt',
              section: 'Levels',
              label: 'AF gain up',
              sequence: ['ArrowUp'],
              modifiers: ['ALT'],
              action: 'adjust_af_level',
              repeatable: true,
              params: { delta: 5 },
            },
          ],
        },
        onAction,
      });
      const input = document.createElement('input');
      input.type = 'text';
      document.body.appendChild(input);
      input.focus();
      expect(document.activeElement).toBe(input);

      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', altKey: true, bubbles: true, cancelable: true }));

      expect(onAction).not.toHaveBeenCalled();
    });

    it('still tunes when the same arrow keys are pressed with focus on document.body', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });

      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp' }));
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight' }));
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft' }));

      expect(onAction).toHaveBeenCalledTimes(3);
      expect(onAction).toHaveBeenCalledWith(
        expect.objectContaining({ action: 'tune', params: { direction: 'up', fine: false } }),
      );
    });

    it('still dispatches non-arrow shortcuts while an owning widget holds focus', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      appendFocusedOwner('both');

      window.dispatchEvent(new KeyboardEvent('keydown', { key: '7', bubbles: true, cancelable: true }));

      expect(onAction).toHaveBeenCalledWith(
        expect.objectContaining({ action: 'band_select', params: { index: 7 } }),
      );
    });

    it('disarms a pending leader sequence when an arrow is owned by the focused widget', () => {
      const onAction = vi.fn();
      const target = mountHandler({ config: arrowConfig, onAction });

      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'g' }));
      flushSync();
      expect(target.querySelector('.keyboard-leader-pill')).not.toBeNull();

      const owner = appendFocusedOwner('both');
      press('ArrowUp');
      flushSync();
      expect(target.querySelector('.keyboard-leader-pill')).toBeNull();

      owner.blur();
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'v', bubbles: true, cancelable: true }));
      expect(onAction).not.toHaveBeenCalledWith(
        expect.objectContaining({ action: 'focus_target' }),
      );
    });

    it('the wheelControl mount retracts the declaration when editable flips while focused', () => {
      const onAction = vi.fn();
      mountHandler({ config: arrowConfig, onAction });
      const node = document.createElement('div');
      node.tabIndex = 0;
      document.body.appendChild(node);
      node.focus();
      const editableLease = { view: { editable: true }, wheel: vi.fn() };
      const action = wheelControl(node, { view: { editable: true }, lease: editableLease });
      expect(node.getAttribute('data-owns-arrows')).toBe('both shift');

      press('ArrowUp');
      expect(onAction).not.toHaveBeenCalled();

      action.update({ view: { editable: false }, lease: editableLease });
      expect(node.getAttribute('data-owns-arrows')).toBeNull();

      press('ArrowUp');
      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'tune', params: { direction: 'up', fine: false } }),
      );

      action.destroy();
      node.remove();
    });
  });

  it('supports leader sequences for focus actions', () => {
    const onAction = vi.fn();
    mountHandler({ config, onAction });

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'g' }));
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'v' }));

    expect(onAction).toHaveBeenCalledWith(
      expect.objectContaining({ action: 'focus_target', params: { target: 'vfo' } }),
    );
  });

  describe('shared-prefix leader sequences (MOR-1636)', () => {
    const sharedPrefixConfig: KeyboardConfig = {
      ...config,
      bindings: [
        ...config.bindings,
        {
          id: 'focus-af',
          section: 'Focus',
          label: 'Focus AF',
          sequence: ['g', 'a'],
          action: 'focus_target',
          params: { target: 'af' },
        },
        {
          id: 'focus-rf',
          section: 'Focus',
          label: 'Focus RF',
          sequence: ['g', 'r'],
          action: 'focus_target',
          params: { target: 'rf' },
        },
        {
          id: 'focus-filter',
          section: 'Focus',
          label: 'Focus Filter',
          sequence: ['g', 'f'],
          action: 'focus_target',
          params: { target: 'filter' },
        },
      ],
    };

    it('keeps every same-prefix candidate available to the continuation resolver', () => {
      const starts = resolveSequenceStarts({ key: 'g' }, sharedPrefixConfig);

      expect(starts.map((binding) => binding.id)).toEqual([
        'focus-vfo', 'focus-af', 'focus-rf', 'focus-filter',
      ]);
      expect(resolveSequenceContinuation(starts, { key: 'f' })).toEqual(
        expect.objectContaining({ id: 'focus-filter', params: { target: 'filter' } }),
      );
    });

    it.each([
      ['a', 'af'],
      ['r', 'rf'],
      ['f', 'filter'],
    ])('dispatches g then %s to the declared focus target', (suffix, target) => {
      const onAction = vi.fn();
      mountHandler({ config: sharedPrefixConfig, onAction });

      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'g' }));
      window.dispatchEvent(new KeyboardEvent('keydown', { key: suffix, bubbles: true, cancelable: true }));

      expect(onAction).toHaveBeenCalledTimes(1);
      expect(onAction).toHaveBeenCalledWith(
        expect.objectContaining({ action: 'focus_target', params: { target } }),
      );
    });

    it('clears the pending leader and dispatches nothing for an invalid suffix', () => {
      const onAction = vi.fn();
      const target = mountHandler({ config: sharedPrefixConfig, onAction });

      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'g' }));
      flushSync();
      expect(target.querySelector('.keyboard-leader-pill')).not.toBeNull();

      const invalid = new KeyboardEvent('keydown', { key: 'x', bubbles: true, cancelable: true });
      window.dispatchEvent(invalid);
      flushSync();

      expect(invalid.defaultPrevented).toBe(false);
      expect(onAction).not.toHaveBeenCalled();
      expect(target.querySelector('.keyboard-leader-pill')).toBeNull();
    });

    it('clears every pending candidate on leader timeout and dispatches nothing', () => {
      vi.useFakeTimers();
      const onAction = vi.fn();
      const target = mountHandler({ config: sharedPrefixConfig, onAction });

      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'g' }));
      flushSync();
      expect(target.querySelector('.keyboard-leader-pill')).not.toBeNull();

      vi.advanceTimersByTime(sharedPrefixConfig.leaderTimeoutMs);
      flushSync();
      expect(target.querySelector('.keyboard-leader-pill')).toBeNull();

      const continuation = new KeyboardEvent('keydown', { key: 'f', bubbles: true, cancelable: true });
      window.dispatchEvent(continuation);

      expect(continuation.defaultPrevented).toBe(false);
      expect(onAction).not.toHaveBeenCalled();
    });
  });

  it('renders the help overlay for the help shortcut', () => {
    const target = mountHandler({ config });

    window.dispatchEvent(new KeyboardEvent('keydown', { key: '?' }));
    flushSync();

    expect(target.querySelector('.keyboard-help-overlay')).not.toBeNull();
    expect(target.textContent).toContain('Test Keyboard Help');
  });

  // MOR-2523 — the default AF/RF chords are Alt/Option+ArrowUp/Down
  // (+Shift), so hints raised on the Alt keydown itself flashed over every
  // control on each keyboard volume/gain adjustment. Alt held ALONE still
  // reveals them, but only after ALT_HINTS_DELAY_MS with no other key down;
  // any other keydown during the hold — including a modifier-only keydown
  // such as the RF chord's Shift — suppresses them for the rest of that
  // hold.
  describe('Alt-held shortcut hints (MOR-2523)', () => {
    const chordConfig: KeyboardConfig = {
      ...config,
      bindings: [
        ...config.bindings,
        {
          id: 'af-level-up',
          section: 'Levels',
          label: 'AF level up',
          sequence: ['ArrowUp'],
          modifiers: ['ALT'],
          action: 'adjust_af_level',
          repeatable: true,
          params: { delta: 5 },
        },
        {
          id: 'rf-gain-up',
          section: 'RF',
          label: 'RF gain up',
          sequence: ['ArrowUp'],
          modifiers: ['ALT', 'SHIFT'],
          action: 'adjust_rf_gain',
          repeatable: true,
          params: { delta: 5 },
        },
      ],
    };

    function keydown(key: string, flags: KeyboardEventInit = {}): void {
      window.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...flags }));
      flushSync();
    }

    function keyup(key: string): void {
      window.dispatchEvent(new KeyboardEvent('keyup', { key, bubbles: true, cancelable: true }));
      flushSync();
    }

    beforeEach(() => {
      vi.useFakeTimers();
    });

    it('reveals the hints only after Alt is held alone past the delay, and hides them on Alt release', () => {
      mountHandler({ config: chordConfig });

      keydown('Alt');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS - 1);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      vi.advanceTimersByTime(1);
      expect(document.body.dataset.shortcutHints).toBe('true');

      keyup('Alt');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    it('an Alt+ArrowUp chord before the delay suppresses the hints for the rest of the hold and still fires adjust_af_level once', () => {
      const onAction = vi.fn();
      mountHandler({ config: chordConfig, onAction });

      keydown('Alt');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      keydown('ArrowUp', { altKey: true });
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'adjust_af_level', params: { delta: 5 } }),
      );
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      expect(onAction).toHaveBeenCalledTimes(1);

      keyup('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    it('a chord key after the hints are shown removes them at once and keeps them off for the rest of the hold', () => {
      const onAction = vi.fn();
      mountHandler({ config: chordConfig, onAction });

      keydown('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS);
      expect(document.body.dataset.shortcutHints).toBe('true');

      keydown('ArrowUp', { altKey: true });
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'adjust_af_level', params: { delta: 5 } }),
      );

      keyup('Alt');
      keydown('ArrowDown', { altKey: true });
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();

      keydown('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS);
      expect(document.body.dataset.shortcutHints).toBe('true');
      keyup('Alt');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    it('the Alt+Shift+ArrowUp RF chord — Shift keydown included — never shows the hints', () => {
      const onAction = vi.fn();
      mountHandler({ config: chordConfig, onAction });

      keydown('Alt');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      keydown('Shift');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();

      keydown('ArrowUp', { altKey: true, shiftKey: true });
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'adjust_rf_gain', params: { delta: 5 } }),
      );

      keyup('Alt');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    it('releasing Alt before the delay shows nothing', () => {
      mountHandler({ config: chordConfig });

      keydown('Alt');
      keyup('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    it('window blur cancels a pending hold and removes already-shown hints', () => {
      mountHandler({ config: chordConfig });

      keydown('Alt');
      window.dispatchEvent(new FocusEvent('blur'));
      flushSync();
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();

      keydown('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS);
      expect(document.body.dataset.shortcutHints).toBe('true');
      window.dispatchEvent(new FocusEvent('blur'));
      flushSync();
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    it('document hidden cancels a pending hold and removes already-shown hints', () => {
      mountHandler({ config: chordConfig });

      try {
        keydown('Alt');
        Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
        vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
        expect(document.body.dataset.shortcutHints).toBeUndefined();

        keydown('Alt');
        vi.advanceTimersByTime(ALT_HINTS_DELAY_MS);
        expect(document.body.dataset.shortcutHints).toBe('true');
        document.dispatchEvent(new Event('visibilitychange'));
        expect(document.body.dataset.shortcutHints).toBeUndefined();
      } finally {
        Reflect.deleteProperty(document, 'visibilityState');
      }
    });

    it('unmounting the handler mid-hold clears the shown hints and the pending timer', () => {
      mountHandler({ config: chordConfig });

      keydown('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS);
      expect(document.body.dataset.shortcutHints).toBe('true');
      components.forEach((component) => unmount(component));
      components = [];
      expect(document.body.dataset.shortcutHints).toBeUndefined();

      mountHandler({ config: chordConfig });
      keydown('Alt');
      components.forEach((component) => unmount(component));
      components = [];
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    it('shows nothing when the profile disables alt hints', () => {
      mountHandler({ config: { ...chordConfig, altHints: false } });

      keydown('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      keyup('Alt');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    // MOR-2793 review leftover (Medium): a held Alt auto-repeats its keydown
    // after a chord. Without `altHoldBlocked` staying set through the rest of
    // that hold, the auto-repeat would start a fresh hint timer.
    it('keeps the hints suppressed when held Alt auto-repeats after a chord', () => {
      const onAction = vi.fn();
      mountHandler({ config: chordConfig, onAction });

      keydown('Alt');
      keydown('ArrowUp', { altKey: true });
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      // Auto-repeat of the still-held Alt (same key, no intervening keyup).
      keydown('Alt', { altKey: true });
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'adjust_af_level' }),
      );

      keyup('Alt');
      keydown('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS);
      expect(document.body.dataset.shortcutHints).toBe('true');
    });

    // MOR-2793 review leftover (Low): hints only for Alt alone — Shift (or
    // Ctrl/Meta) held first, then Alt, must not reveal them after a pause.
    it('never reveals the hints when Alt is not the only held modifier', () => {
      mountHandler({ config: chordConfig });

      keydown('Shift');
      keydown('Alt', { altKey: true, shiftKey: true });
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      keyup('Alt');
      keyup('Shift');

      keydown('Control');
      keydown('Alt', { altKey: true, ctrlKey: true });
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      keyup('Alt');
      keyup('Control');

      keydown('Meta');
      keydown('Alt', { altKey: true, metaKey: true });
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();
    });

    // MOR-2793 review leftover (Low): flipping `enabled` to false mid-hold
    // must clear the scheduled hint timer, not leave it armed.
    it('clears the pending hint timer when enabled goes false mid-hold', () => {
      const enabledState = writable(true);
      const live = fromStore(enabledState);
      const target = document.createElement('div');
      document.body.appendChild(target);
      const component = mount(KeyboardHandler, {
        target,
        props: {
          config: chordConfig,
          onAction: vi.fn(),
          get enabled() { return live.current; },
        },
      });
      components.push(component);
      flushSync();

      keydown('Alt');
      expect(document.body.dataset.shortcutHints).toBeUndefined();
      enabledState.set(false);
      flushSync();
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS * 10);
      expect(document.body.dataset.shortcutHints).toBeUndefined();

      keyup('Alt');
      enabledState.set(true);
      flushSync();
      keydown('Alt');
      vi.advanceTimersByTime(ALT_HINTS_DELAY_MS);
      expect(document.body.dataset.shortcutHints).toBe('true');
    });
  });

  // MOR-1449 — rigs/_keyboard-default.toml used to bind the bare "Tab" key
  // to the `vfo_swap` action ("swap-vfo"). rig_loader.py loads that shared
  // default for EVERY rig profile and merges rig-local overrides on top
  // (profiles/rig_loader.py:1259), so all eight rig profiles inherited the
  // binding — not just ic7300.toml, which never declared it itself. Because
  // `resolveAction` matched it like any other single-key binding,
  // `handleKeydown` called `event.preventDefault()` on every Tab press
  // outside a form field — which silently ate the browser's native
  // focus-traversal everywhere in the app, not just on the bound action.
  // The dead binding has since been deleted from the TOML (MOR-1449 fix),
  // but Tab must never be assignable to a shortcut regardless of what any
  // current or future rig profile's config declares — this config object
  // reconstructs the pre-fix shape to pin that invariant directly.
  const configWithTabBinding: KeyboardConfig = {
    ...config,
    bindings: [
      ...config.bindings,
      {
        id: 'swap-vfo',
        section: 'VFO',
        label: 'Swap VFO',
        sequence: ['Tab'],
        action: 'vfo_swap',
      },
      {
        id: 'focus-af',
        section: 'Focus',
        label: 'Go to AF',
        sequence: ['g', 'a'],
        action: 'focus_target',
        params: { target: 'af' },
      },
    ],
  };

  it('never intercepts Tab, even when a rig config binds it to a shortcut', () => {
    const onAction = vi.fn();
    mountHandler({ config: configWithTabBinding, onAction });

    const event = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
    expect(onAction).not.toHaveBeenCalled();
  });

  it('never intercepts Shift+Tab, even when a rig config binds Tab to a shortcut', () => {
    const onAction = vi.fn();
    mountHandler({ config: configWithTabBinding, onAction });

    const event = new KeyboardEvent('keydown', {
      key: 'Tab', shiftKey: true, bubbles: true, cancelable: true,
    });
    window.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
    expect(onAction).not.toHaveBeenCalled();
  });

  it('still dispatches other single-key actions when a Tab binding is present', () => {
    const onAction = vi.fn();
    mountHandler({ config: configWithTabBinding, onAction });

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp' }));

    expect(onAction).toHaveBeenCalledWith(
      expect.objectContaining({ action: 'tune', params: { direction: 'up', fine: false } }),
    );
  });

  // Reproduces the round-2 review finding: an early `return` on Tab BEFORE
  // the `if (pendingSequence)` branch would skip `clearLeaderState()`. Pre-fix,
  // Tab mid-sequence disarmed the leader fine (it simply didn't match the
  // recorded second key, so `resolveSequenceContinuation` returned null and
  // `clearLeaderState()` still ran). A naive Tab guard placed above that
  // branch would regress it: the leader pill would stay armed and the NEXT
  // keystroke ('a' here) would be swallowed for up to leaderTimeoutMs and
  // could fire an unintended `focus_target` action instead of doing nothing.
  it('disarms a pending leader sequence on Tab instead of leaving it armed', () => {
    const onAction = vi.fn();
    const target = mountHandler({ config: configWithTabBinding, onAction });

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'g' }));
    flushSync();
    expect(target.querySelector('.keyboard-leader-pill')).not.toBeNull();

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
    flushSync();
    expect(target.querySelector('.keyboard-leader-pill')).toBeNull();

    const followUp = new KeyboardEvent('keydown', { key: 'a', bubbles: true, cancelable: true });
    window.dispatchEvent(followUp);

    expect(onAction).not.toHaveBeenCalled();
    expect(followUp.defaultPrevented).toBe(false);
  });

  // MOR-1444 / MOR-1480 / MOR-7237: every rig profile's keyboard config binds
  // "1".."9" to band_select. A digit typed on a VFO frequency display never
  // reaches that binding: the tile around the display, which knows the receiver
  // and the VFO, answers it. Everywhere else the band hotkeys are untouched.
  describe('a digit typed on a VFO frequency display (MOR-7237)', () => {
    const configWithDigitBinding: KeyboardConfig = {
      ...config,
      bindings: [
        ...config.bindings,
        {
          id: 'band-7', section: 'Band', label: 'Select band 7',
          sequence: ['7'], action: 'band_select', params: { index: 7 },
        },
        {
          id: 'focus-af', section: 'Focus', label: 'Go to AF',
          sequence: ['g', 'a'], action: 'focus_target', params: { target: 'af' },
        },
      ],
    };

    /** VfoSurface.svelte's DOM shape: a tile with the receiver-wide
     *  `data-vfo-active` flag around the `[data-vfo-freq]` span. */
    function appendVfoFreqDisplay({ active = true }: { active?: boolean } = {}) {
      const tile = document.createElement('div');
      tile.setAttribute('data-vfo-tile', '');
      tile.setAttribute('data-vfo-active', String(active));
      const wrapper = document.createElement('span');
      wrapper.setAttribute('data-vfo-freq', '');
      const readout = document.createElement('div');
      readout.tabIndex = 0;
      wrapper.appendChild(readout);
      tile.appendChild(wrapper);
      document.body.appendChild(tile);
      const digits: string[] = [];
      answerFrequencyDigits((trigger, digit) => {
        expect(trigger).toBe(readout);
        digits.push(digit);
      })(tile);
      return { readout, digits };
    }

    function press(key: string, init: KeyboardEventInit = {}): KeyboardEvent {
      const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init });
      (document.activeElement ?? window).dispatchEvent(event);
      flushSync();
      return event;
    }

    it.each([true, false])('goes to the focused display (active receiver: %s), not to the band hotkey nor to an entry field elsewhere', (active) => {
      const onAction = vi.fn();
      mountHandler({ config: configWithDigitBinding, onAction });
      const other = document.createElement('input');
      other.setAttribute('data-freq-entry', '');
      document.body.appendChild(other);
      const { readout, digits } = appendVfoFreqDisplay({ active });
      readout.focus();

      const event = press('7');

      expect(event.defaultPrevented).toBe(true);
      expect(digits).toEqual(['7']);
      expect(onAction).not.toHaveBeenCalled();
      expect(other.value).toBe('');
      expect(document.activeElement).toBe(readout);
    });

    it('still selects a band when focus is elsewhere', () => {
      const onAction = vi.fn();
      mountHandler({ config: configWithDigitBinding, onAction });
      const { digits } = appendVfoFreqDisplay();

      press('7');

      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'band_select', params: { index: 7 } }),
      );
      expect(digits).toEqual([]);
    });

    it('swallows the auto-repeat of a held digit', () => {
      const onAction = vi.fn();
      mountHandler({ config: configWithDigitBinding, onAction });
      const { readout, digits } = appendVfoFreqDisplay();
      readout.focus();

      press('7');
      expect(press('7', { repeat: true }).defaultPrevented).toBe(true);
      press('7', { repeat: true });

      expect(digits).toEqual(['7']);
      expect(onAction).not.toHaveBeenCalled();
    });

    it('leaves a digit that is part of a composition to the input method', () => {
      const onAction = vi.fn();
      mountHandler({ config: configWithDigitBinding, onAction });
      const { readout, digits } = appendVfoFreqDisplay();
      readout.focus();

      expect(press('7', { isComposing: true }).defaultPrevented).toBe(false);

      expect(digits).toEqual([]);
      expect(onAction).not.toHaveBeenCalled();
    });

    // MOR-1444 B2: "g" arms the leader; a digit on the display must disarm it,
    // or a later "a" completes "g a" into an unintended focus_target.
    it('disarms a pending leader sequence', () => {
      const onAction = vi.fn();
      const target = mountHandler({ config: configWithDigitBinding, onAction });
      const { readout, digits } = appendVfoFreqDisplay();

      press('g');
      expect(target.querySelector('.keyboard-leader-pill')).not.toBeNull();
      readout.focus();
      press('7');
      expect(target.querySelector('.keyboard-leader-pill')).toBeNull();
      expect(digits).toEqual(['7']);

      readout.blur();
      press('a');
      expect(onAction).not.toHaveBeenCalled();
    });

    // A browser runs microtasks between two listeners of one key press, so the
    // dialog's field already has the focus when the press reaches `window`.
    it('disarms the leader and picks no band when the answer has moved the focus to a field', () => {
      const onAction = vi.fn();
      const target = mountHandler({ config: configWithDigitBinding, onAction });
      const readout = document.createElement('div'), field = document.createElement('input');
      readout.setAttribute('data-vfo-freq', '');
      readout.tabIndex = 0;
      document.body.append(readout, field);
      answerFrequencyDigits(() => field.focus())(readout);

      press('g');
      expect(target.querySelector('.keyboard-leader-pill')).not.toBeNull();
      readout.focus();
      press('7');

      expect(document.activeElement).toBe(field);
      expect(target.querySelector('.keyboard-leader-pill')).toBeNull();
      expect(onAction).not.toHaveBeenCalled();
    });

    // MOR-1444 B3: Cmd+1 switches tabs in most browsers.
    it.each(['ctrlKey', 'metaKey', 'altKey'] as const)('leaves a %s digit to the browser', (modifier) => {
      mountHandler({ config: configWithDigitBinding });
      const { readout, digits } = appendVfoFreqDisplay();
      readout.focus();

      expect(press('7', { [modifier]: true }).defaultPrevented).toBe(false);
      expect(digits).toEqual([]);
    });

    it('leaves the digit to a local extension that owns the keyboard', () => {
      const onAction = vi.fn();
      mountHandler({ config: configWithDigitBinding, onAction });
      const { readout, digits } = appendVfoFreqDisplay();
      readout.focus();
      setLocalExtensionKeyboardScope('extension-input');
      try {
        expect(press('7').defaultPrevented).toBe(false);
      } finally {
        resetLocalExtensionKeyboardScope();
      }
      expect(digits).toEqual([]);
      expect(onAction).not.toHaveBeenCalled();
    });

    // MOR-1480: the primitive can carry the hook on its own root.
    it.each([true, false])('reaches a standalone FrequencyDisplayInteractive (active: %s)', (active) => {
      const onAction = vi.fn();
      mountHandler({ config: configWithDigitBinding, onAction });
      const target = document.createElement('div');
      document.body.appendChild(target);
      components.push(mount(FrequencyDisplayInteractive, { target, props: { freq: 14074000, active } }));
      flushSync();
      const received = vi.fn();
      answerFrequencyDigits(received)(target);
      target.querySelector<HTMLElement>('.freq')!.focus();

      expect(press('7').defaultPrevented).toBe(true);
      expect(received).toHaveBeenCalledOnce();
      expect(onAction).not.toHaveBeenCalled();
    });

    describe('on the real VfoSurface', () => {
      const unknownSlot: RadioViewModel = {
        ...topologyFixtures['1/ab'],
        vfos: [{ ...topologyFixtures['1/ab'].vfos[0], slot: { kind: 'unknown' } }],
      };
      const relative: RadioViewModel = {
        ...topologyFixtures['1/ab'],
        vfos: topologyFixtures['1/ab'].vfos.map((vfo, index) => ({
          ...vfo, slot: { kind: 'relative', role: index === 0 ? 'selected' : 'unselected' },
        })),
      };
      const main = (vfo: VfoSelection['slot']): VfoSelection => ({ receiver: 'MAIN', slot: vfo });
      const rows: [string, 'semantic' | 'sdr' | 'standard', RadioViewModel, VfoSelection][] = [
        ...(['semantic', 'sdr', 'standard'] as const).flatMap((appearance) => [
          ['MAIN', appearance, topologyFixtures['2/main_sub'], main({ kind: 'unslotted' })],
          ['SUB', appearance, topologyFixtures['2/main_sub'], { receiver: 'SUB', slot: { kind: 'unslotted' } }],
          ['A', appearance, topologyFixtures['1/ab'], main({ kind: 'slotted', id: 'A' })],
          ['selected', appearance, relative, main({ kind: 'relative', role: 'selected' })],
          ['unknown', appearance, unknownSlot, main({ kind: 'unknown' })],
        ] as [string, 'semantic' | 'sdr' | 'standard', RadioViewModel, VfoSelection][]),
        ['B', 'standard', topologyFixtures['1/ab'], main({ kind: 'slotted', id: 'B' })],
        ['unselected', 'standard', relative, main({ kind: 'relative', role: 'unselected' })],
      ];

      it.each(rows)('names the %s VFO of the focused %s readout', (_name, appearance, viewModel, expected) => {
        const onAction = vi.fn();
        const onFrequencyDigit = vi.fn();
        mountHandler({ config: configWithDigitBinding, onAction });
        const target = document.createElement('div');
        document.body.appendChild(target);
        components.push(mount(VfoSurface, { target, props: {
          viewModel, appearance, onTuneFrequency: vi.fn(), onFrequencyDigit,
          onOpenFrequencyEntry: vi.fn(),
        } }));
        flushSync();
        const slot = expected.slot.kind === 'slotted' ? expected.slot.id
          : expected.slot.kind === 'relative' ? expected.slot.role : expected.slot.kind;
        const tile = target.querySelector<HTMLElement>(
          `.vfo-tile[data-vfo-receiver="${expected.receiver}"][data-vfo-slot="${slot}"]`,
        )!;
        const readout = tile.querySelector<HTMLElement>('[data-vfo-freq][tabindex="0"], [data-vfo-freq] [tabindex="0"]')!;
        readout.focus();
        expect(document.activeElement).toBe(readout);

        press('7');

        expect(onFrequencyDigit).toHaveBeenCalledExactlyOnceWith(expected, readout, '7');
        expect(onAction).not.toHaveBeenCalled();
      });
    });
  });

  // MOR-2754 — the Escape that finishes a wheel adjustment must not also
  // fire the global clear_rit_xit binding (Escape in
  // rigs/_keyboard-default.toml). wheel-control.ts arms on click/Enter; its
  // key handler disarmed on Escape but let the event bubble to the window
  // layer, clearing the RIT/XIT offset as a side effect. The armed Escape
  // is consumed; a bare Escape on an unarmed control still clears.
  describe('Escape during a wheel adjustment (MOR-2754)', () => {
    const escapeConfig: KeyboardConfig = {
      ...config,
      bindings: [
        {
          id: 'clear-rit-xit',
          section: 'RIT/XIT',
          label: 'Clear offset',
          sequence: ['Escape'],
          action: 'clear_rit_xit',
        },
      ],
    };

    function mountFocusedValueControl(): HTMLElement {
      const target = document.createElement('div');
      document.body.appendChild(target);
      components.push(mount(ValueControl, {
        target,
        props: {
          value: 5, min: 0, max: 10, step: 1, renderer: 'hbar',
          label: 'AF', onChange: vi.fn(),
        },
      }));
      flushSync();
      const slider = target.querySelector<HTMLElement>('[role="slider"]')!;
      slider.focus();
      expect(document.activeElement).toBe(slider);
      return slider;
    }

    function pressEscape(target: HTMLElement): void {
      target.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
      flushSync();
    }

    it('consumes the Escape that ends a wheel adjustment: disarmed, no clear_rit_xit', () => {
      const onAction = vi.fn();
      mountHandler({ config: escapeConfig, onAction });
      const slider = mountFocusedValueControl();
      expect(slider.dataset.wheelArmed).toBe('false');

      slider.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
      flushSync();
      expect(slider.dataset.wheelArmed).toBe('true');
      expect(onAction).not.toHaveBeenCalled();
      onAction.mockClear();

      pressEscape(slider);

      expect(slider.dataset.wheelArmed).toBe('false');
      expect(onAction).not.toHaveBeenCalledWith(
        expect.objectContaining({ action: 'clear_rit_xit' }),
      );
    });

    it('still dispatches clear_rit_xit on Escape when the control is not armed', () => {
      const onAction = vi.fn();
      mountHandler({ config: escapeConfig, onAction });
      const slider = mountFocusedValueControl();
      expect(slider.dataset.wheelArmed).toBe('false');

      pressEscape(slider);

      expect(slider.dataset.wheelArmed).toBe('false');
      expect(onAction).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ action: 'clear_rit_xit' }),
      );
    });
  });
});

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { mount, unmount, flushSync } from 'svelte';
import { formatOffset, formatOffsetKHz, shouldShowPanel } from '../rit-utils';
import type { ControlDomain } from '$lib/types/capabilities';
import { toRitXitProps } from '$lib/runtime/props/panel-props';
import { controlTooltip } from '$lib/i18n/control-tooltip';

const exactRitDomain: ControlDomain = {
  mapping: 'identity', raw_min: -9999, raw_max: 9999, raw_step: 1, raw_origin: 0,
  display_min: '-9999' as never, display_max: '9999' as never,
  display_step: '1' as never, display_origin: '0' as never,
  display_unit: 'Hz', quantization: 'reject', restoration: 'exact',
};

const mockProps = {
  ritActive: false,
  ritOffset: 0,
  xitActive: false,
  xitOffset: 0,
  hasRit: true,
  hasXit: true,
  ritDomain: undefined as ControlDomain | null | undefined,
  xitKnown: true,
  xitUnavailableReason: undefined as string | undefined,
};

const mockHandlers = {
  onRitToggle: vi.fn(),
  onXitToggle: vi.fn(),
  onRitOffsetChange: vi.fn(),
  onXitOffsetChange: vi.fn(),
  onClear: vi.fn(),
};

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveRitXitProps: () => mockProps,
  getRitXitHandlers: () => mockHandlers,
}));

import RitXitPanel from '../RitXitPanel.svelte';

let components: ReturnType<typeof mount>[] = [];

function mountPanel(overrides?: Partial<typeof mockProps>) {
  if (overrides) Object.assign(mockProps, overrides);
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(RitXitPanel, { target });
  flushSync();
  components.push(component);
  return target;
}

beforeEach(() => {
  components = [];
  Object.assign(mockProps, {
    ritActive: false, ritOffset: 0, xitActive: false, xitOffset: 0,
    hasRit: true, hasXit: true,
    ritDomain: undefined, xitKnown: true, xitUnavailableReason: undefined,
  });
  mockHandlers.onRitToggle = vi.fn();
  mockHandlers.onXitToggle = vi.fn();
  mockHandlers.onRitOffsetChange = vi.fn();
  mockHandlers.onXitOffsetChange = vi.fn();
  mockHandlers.onClear = vi.fn();
});

afterEach(() => {
  components.forEach((component) => unmount(component));
  document.body.innerHTML = '';
});

// ---------------------------------------------------------------------------
// formatOffset
// ---------------------------------------------------------------------------

describe('formatOffset', () => {
  
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

it('returns "±0 Hz" for zero', () => {
    expect(formatOffset(0)).toBe('±0 Hz');
  });

  it('returns "+120 Hz" for positive 120', () => {
    expect(formatOffset(120)).toBe('+120 Hz');
  });

  it('returns "+1 Hz" for positive 1', () => {
    expect(formatOffset(1)).toBe('+1 Hz');
  });

  it('returns Unicode minus for negative values', () => {
    expect(formatOffset(-50)).toBe('\u221250 Hz');
  });

  it('returns "−50 Hz" for -50 (Unicode minus sign)', () => {
    expect(formatOffset(-50)).toBe('−50 Hz');
  });

  it('returns "−1 Hz" for -1', () => {
    expect(formatOffset(-1)).toBe('−1 Hz');
  });

  it('handles large positive offset', () => {
    expect(formatOffset(9999)).toBe('+9999 Hz');
  });

  it('handles large negative offset', () => {
    expect(formatOffset(-9999)).toBe('−9999 Hz');
  });

  it('positive sign is ASCII + not Unicode', () => {
    expect(formatOffset(100)[0]).toBe('+');
  });

  it('negative sign is Unicode minus U+2212 not ASCII hyphen', () => {
    expect(formatOffset(-100).charCodeAt(0)).toBe(0x2212);
  });
});

// ---------------------------------------------------------------------------
// formatOffsetKHz (MOR-480 — RIT/XIT display in kHz; value stays Hz)
// ---------------------------------------------------------------------------

describe('formatOffsetKHz', () => {
  it('returns "±0 kHz" for zero', () => {
    expect(formatOffsetKHz(0)).toBe('±0 kHz');
  });

  it('returns "+5.00 kHz" for +5000 Hz', () => {
    expect(formatOffsetKHz(5000)).toBe('+5.00 kHz');
  });

  it('returns "−5.00 kHz" for -5000 Hz (Unicode minus)', () => {
    expect(formatOffsetKHz(-5000)).toBe('−5.00 kHz');
  });

  it('returns "+0.05 kHz" for +50 Hz', () => {
    expect(formatOffsetKHz(50)).toBe('+0.05 kHz');
  });

  it('returns "+10.00 kHz" for +9999 Hz (2-dp rounding)', () => {
    expect(formatOffsetKHz(9999)).toBe('+10.00 kHz');
  });

  it('returns "−10.00 kHz" for -9999 Hz (2-dp rounding)', () => {
    expect(formatOffsetKHz(-9999)).toBe('−10.00 kHz');
  });

  it('positive sign is ASCII + not Unicode', () => {
    expect(formatOffsetKHz(100)[0]).toBe('+');
  });

  it('negative sign is Unicode minus U+2212 not ASCII hyphen', () => {
    expect(formatOffsetKHz(-100).charCodeAt(0)).toBe(0x2212);
  });
});

// ---------------------------------------------------------------------------
// shouldShowPanel
// ---------------------------------------------------------------------------

describe('shouldShowPanel', () => {
  it('returns true when both hasRit and hasXit are true', () => {
    expect(shouldShowPanel(true, true)).toBe(true);
  });

  it('returns true when only hasRit is true', () => {
    expect(shouldShowPanel(true, false)).toBe(true);
  });

  it('returns true when only hasXit is true', () => {
    expect(shouldShowPanel(false, true)).toBe(true);
  });

  it('returns false when both hasRit and hasXit are false', () => {
    expect(shouldShowPanel(false, false)).toBe(false);
  });
});

describe('CLEAR button', () => {
  it('renders a CLEAR action button', () => {
    const target = mountPanel();
    const btn = target.querySelector<HTMLButtonElement>('.clear-row button');
    expect(btn).not.toBeNull();
    expect(btn?.textContent?.trim()).toBe('CLEAR');
  });

  it('CLEAR button is never data-active="true" (action-button, not a toggle)', () => {
    const target = mountPanel();
    const btn = target.querySelector<HTMLButtonElement>('.clear-row button');
    expect(btn?.dataset.active).not.toBe('true');
  });

  it('calls onClear when CLEAR button is clicked', () => {
    const target = mountPanel();
    const btn = target.querySelector<HTMLButtonElement>('.clear-row button');
    btn?.click();
    flushSync();
    expect(mockHandlers.onClear).toHaveBeenCalledOnce();
  });
});

describe('RitXitPanel component', () => {

  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('renders the Offset slider when visible', () => {
    const target = mountPanel();
    const labels = Array.from(target.querySelectorAll('.vc-label')).map((el) => el.textContent);
    expect(labels).toContain('Offset');
    expect(target.querySelectorAll('.vc-bipolar')).toHaveLength(1);
  });

  it('uses the shared offset constraints', () => {
    const target = mountPanel();
    const slider = target.querySelector<HTMLElement>('[role="slider"]');
    expect(slider?.getAttribute('aria-valuemin')).toBe('-9999');
    expect(slider?.getAttribute('aria-valuemax')).toBe('9999');
  });

  it('calls onRitOffsetChange when the offset slider changes by default', () => {
    const target = mountPanel();
    const slider = target.querySelector<HTMLElement>('[role="slider"]');
    slider!.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    vi.advanceTimersByTime(60);

    expect(mockHandlers.onRitOffsetChange).toHaveBeenCalled();
  });

  it('calls onXitOffsetChange when only XIT is active', () => {
    const target = mountPanel({ xitActive: true });
    const slider = target.querySelector<HTMLElement>('[role="slider"]');
    slider!.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    vi.advanceTimersByTime(60);

    expect(mockHandlers.onXitOffsetChange).toHaveBeenCalled();
  });

  it('keeps the legacy control only when the RIT domain is absent', () => {
    const target = mountPanel({ ritDomain: undefined });
    expect(target.querySelector('[role="slider"]')?.getAttribute('aria-valuemin')).toBe('-9999');
  });

  it('fails closed when an advertised RIT domain is invalid', () => {
    const target = mountPanel({ ritDomain: null });
    expect(target.querySelector('[role="slider"]')).toBeNull();
    expect(mockHandlers.onRitOffsetChange).not.toHaveBeenCalled();
  });

  it('uses the exact RIT lattice without emitting on initial zero', () => {
    const target = mountPanel({ ritDomain: exactRitDomain, ritOffset: 0 });
    const slider = target.querySelector<HTMLElement>('[role="slider"]')!;
    expect(slider.getAttribute('aria-valuemin')).toBe('-9999');
    expect(slider.getAttribute('aria-valuemax')).toBe('9999');
    expect(mockHandlers.onRitOffsetChange).not.toHaveBeenCalled();

    slider.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    vi.advanceTimersByTime(60);
    slider.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }));
    vi.advanceTimersByTime(60);
    // MOR-2909: the arrows step by the domain's raw_step (1 Hz here), as
    // Standard's offsetPolicy does — never the legacy hardcoded 50.
    expect(mockHandlers.onRitOffsetChange.mock.calls).toEqual([[1], [0]]);
  });

  it('fails closed for an exact domain with an invalid current value or unavailable encoding', () => {
    expect(mountPanel({ ritDomain: exactRitDomain, ritOffset: 10000 }).querySelector('[role="slider"]')).toBeNull();
    expect(mountPanel({ ritDomain: { ...exactRitDomain, restoration: 'unavailable' }, ritOffset: 0 }).querySelector('[role="slider"]')).toBeNull();
  });

  it('keeps the XIT-leading intent route while encoding the exact RIT domain', () => {
    const target = mountPanel({ ritDomain: exactRitDomain, ritActive: false, xitActive: true, xitOffset: 0 });
    target.querySelector<HTMLElement>('[role="slider"]')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }));
    vi.advanceTimersByTime(60);
    // MOR-2909: one raw_step (1 Hz), not the legacy hardcoded 50.
    expect(mockHandlers.onXitOffsetChange).toHaveBeenCalledWith(1);
  });
});

/**
 * MOR-2909 (MOR-2215 audit F1) — the legacy host follows the Standard
 * rulings from MOR-2524 slice 2a / MOR-2727: a double-click on the offset
 * track sends no reset (CLEAR stays the reset), and the arrows step by the
 * domain's raw_step immediately, exactly as `RitXitScanSurface`'s
 * `offsetPolicy` (debounceMs: 0, `reset` refuses) does.
 */
describe('RitXitPanel — track reset and arrow policy follow Standard (MOR-2909)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('a double-click on the offset track sends no command — CLEAR stays the reset', () => {
    const target = mountPanel({ ritActive: true, ritOffset: 500 });
    target.querySelector<HTMLElement>('[role="slider"]')!
      .dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    flushSync();
    vi.advanceTimersByTime(60);

    expect(mockHandlers.onRitOffsetChange).not.toHaveBeenCalled();
    expect(mockHandlers.onXitOffsetChange).not.toHaveBeenCalled();
    expect(mockHandlers.onClear).not.toHaveBeenCalled();
  });

  it('a double-click on the offset track sends no command in XIT-leading mode either', () => {
    const target = mountPanel({ ritActive: false, xitActive: true, xitOffset: -500 });
    target.querySelector<HTMLElement>('[role="slider"]')!
      .dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    flushSync();
    vi.advanceTimersByTime(60);

    expect(mockHandlers.onXitOffsetChange).not.toHaveBeenCalled();
  });

  it('arrows dispatch immediately, with no keyboard debounce, as Standard does', () => {
    const target = mountPanel({ ritActive: true, ritOffset: 0 });
    target.querySelector<HTMLElement>('[role="slider"]')!
      .dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    flushSync();
    // No advanceTimersByTime: Standard's offsetPolicy rides debounceMs: 0,
    // so the command must already be on the wire.
    expect(mockHandlers.onRitOffsetChange).toHaveBeenCalledExactlyOnceWith(50);
  });

  it('without a domain the arrows keep the legacy 50 Hz fallback step', () => {
    const target = mountPanel({ ritActive: true, ritOffset: 0 });
    target.querySelector<HTMLElement>('[role="slider"]')!
      .dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    flushSync();
    expect(mockHandlers.onRitOffsetChange).toHaveBeenCalledExactlyOnceWith(50);
  });
});

describe('RIT exact-domain mapper', () => {
  it.each([null, 1, [], {}, { mapping: 'future' }, { mapping: 'identity', raw_origin: 0 }])('rejects advertised malformed domain %p', (rit) => {
    expect(toRitXitProps(null, { controls: { rit } } as any).ritDomain).toBeNull();
  });

  it('distinguishes an absent domain from a validated exact domain', () => {
    expect(toRitXitProps(null, null).ritDomain).toBeUndefined();
    expect(toRitXitProps(null, { controls: {} } as any).ritDomain).toBeUndefined();
    expect(toRitXitProps(null, { controls: { rit: exactRitDomain } } as any).ritDomain).toBe(exactRitDomain);
  });

  it.each([
    { get controls() { throw new Error('controls getter'); } },
    { controls: new Proxy({}, { getOwnPropertyDescriptor() { throw new Error('own key trap'); } }) },
    { controls: Object.defineProperty({}, 'rit', { get() { throw new Error('rit getter'); } }) },
    (() => {
      const { proxy, revoke } = Proxy.revocable({}, {});
      revoke();
      return { controls: proxy };
    })(),
  ])('fails closed without throwing for trapped domain acquisition', (caps) => {
    expect(() => toRitXitProps(null, caps as any).ritDomain).not.toThrow();
    expect(toRitXitProps(null, caps as any).ritDomain).toBeNull();
  });

  it('fails closed for revoked capabilities before capability-tag lookup', () => {
    const { proxy, revoke } = Proxy.revocable({}, {});
    revoke();

    expect(() => toRitXitProps(null, proxy as any)).not.toThrow();
    const props = toRitXitProps(null, proxy as any);
    expect(props.hasRit).toBe(false);
    expect(props.hasXit).toBe(false);
    expect(props.ritDomain).toBeNull();
  });
});

/**
 * A12 (MOR-1409, Core #2317, coordinator adjudication comment 5246487510)
 * — a connected receiver that has never reported `ritFreq`/`xitFreq`
 * (optional fields) passes the `hasRit`/`hasXit` capability gate with a
 * `NaN` offset (panel-props.ts no longer fabricates `?? 0`). Unguarded,
 * `formatOffsetKHz(NaN)` renders the literal "−NaN kHz" (verifier-executed
 * probe on the unguarded candidate). The local `formatOffsetDisplay` guard
 * renders an unlit, EMPTY box in a reserved slot (MOR-2667) — never a
 * placeholder.
 */
describe('RitXitPanel — no "NaN" leak for an unobserved offset (MOR-1409 A12)', () => {
  it('does not render a "NaN" substring for the RIT offset readout when ritOffset is non-finite', () => {
    const target = mountPanel({ ritActive: true, ritOffset: Number.NaN });
    const offsetText = target.querySelector('.offset')?.textContent ?? '';
    expect(offsetText).not.toMatch(/NaN/);
  });

  it('renders an empty, unlit RIT offset readout for a non-finite RIT offset — never a placeholder (MOR-2667)', () => {
    const target = mountPanel({ ritActive: true, ritOffset: Number.NaN });
    const offsetText = target.querySelector('.offset')?.textContent ?? '';
    expect(offsetText).toBe('');
    expect(target.textContent).not.toContain('---');
  });

  it('does not render a "NaN" substring for the XIT offset readout when xitOffset is non-finite', () => {
    const target = mountPanel({ xitActive: true, ritActive: false, xitOffset: Number.NaN });
    const offsetSpans = target.querySelectorAll('.offset');
    // XIT's span is the second `.offset` element when both hasRit/hasXit.
    const xitOffsetText = offsetSpans[offsetSpans.length - 1]?.textContent ?? '';
    expect(xitOffsetText).not.toMatch(/NaN/);
    expect(xitOffsetText).toBe('');
  });

  it('still renders the real formatted offset for a finite value', () => {
    const target = mountPanel({ ritActive: true, ritOffset: 5000 });
    const offsetText = target.querySelector('.offset')?.textContent ?? '';
    expect(offsetText).toBe('+5.00 kHz');
  });
});

// ---------------------------------------------------------------------------
// MOR-2667 — the unread offset keeps its reserved slot
// ---------------------------------------------------------------------------

describe('RitXitPanel — offset box geometry (MOR-2667)', () => {
  // jsdom has no layout, so the reservation is pinned structurally
  // against the component source (the MOR-2648/MOR-2659 pattern).
  const withoutComments = (source: string) => source
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^\s*\/\/.*$/gm, '');
  const panelSource = withoutComments(readFileSync('src/components-v2/panels/RitXitPanel.svelte', 'utf8'));

  it('keeps the offset box reserved and tabular while unread', () => {
    const rule = panelSource.match(/\.offset \{([^}]*)\}/);
    expect(rule).not.toBeNull();
    // The reservation is sized from the formatter, not a guess: the widest
    // text over the panel's fallback domain (±9999 Hz) is
    // formatOffsetKHz(±9999), '+10.00 kHz' / '−10.00 kHz' (10 characters),
    // and the CSS reserves that many ch.
    const widest = formatOffsetKHz(9999);
    expect(widest).toBe('+10.00 kHz');
    expect(rule![1]).toContain(`min-inline-size: ${widest.length}ch`);
    expect(rule![1]).toContain('tabular-nums');
  });
});

describe('XIT while the other side transmits (MOR-6307)', () => {
  it('stays in the panel, greyed, with the reason as its tooltip', () => {
    const reason = 'XIT works on the side that transmits. Select that side first.';
    const target = mountPanel({ xitKnown: false, xitUnavailableReason: reason });
    const key = (name: string) => [...target.querySelectorAll('button')]
      .find((button) => button.textContent?.trim() === name)!;
    expect(key('XIT').disabled).toBe(true);
    expect(key('XIT').title).toBe(controlTooltip('xitToggle', reason, key('XIT').dataset.shortcutHint));
    expect(key('RIT').disabled).toBe(false);
  });
});

import { readFileSync } from 'node:fs';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import type { ControlFeedback } from '$lib/runtime/adapters/panel-adapters';
import { controlDisplaySteps } from '$lib/radio/filter-controls';
import type { ControlDisplayDomain } from '$lib/radio/filter-controls';
import { toCwProps } from '$lib/runtime/props/panel-props';
import type { Capabilities, ControlDomain } from '$lib/types/capabilities';
import { exactDecimalInteger } from '$lib/types/exact-decimal';

const LEGACY_BREAK_IN: { value: number; label: string }[] = [
  { value: 0, label: 'OFF' }, { value: 1, label: 'SEMI' }, { value: 2, label: 'FULL' },
];
const mockProps = {
  cwPitch: 600,
  keySpeed: 12,
  breakIn: 0 as number | null,
  breakInDelay: 0,
  breakInChoices: LEGACY_BREAK_IN,
  apfMode: 0,
  twinPeak: false,
  currentMode: 'CW',
  apfDisabled: false,
  tpfDisabled: false,
  hasCw: true,
  hasBreakIn: true,
  hasApf: true,
  hasTwinPeak: true,
  autoTuneAvailable: false,
  cwPitchDomain: null as ControlDisplayDomain | null,
  keySpeedDomain: null as ControlDisplayDomain | null,
  breakInDelaySteps: null as readonly number[] | null,
};

const mockHandlers = {
  onCwPitchChange: vi.fn(),
  onKeySpeedChange: vi.fn(),
  onBreakInToggle: vi.fn(),
  onBreakInModeChange: vi.fn(),
  onBreakInDelayChange: vi.fn(),
  onApfChange: vi.fn(),
  onTwinPeakToggle: vi.fn(),
  onAutoTune: vi.fn(),
};

const mockFeedback = {
  confirmed: 64, target: null, requestedTarget: null, phase: 'idle', busy: false,
  availability: 'available', outcome: null, lifecycleId: null, transitionId: null,
  sessionEpoch: 1, scope: { control: 'break-in-delay', receiver: 0 },
  repeatPolicy: 'latest-target-wins',
} as ControlFeedback<number>;
const mockPitchFeedback = {
  ...mockFeedback, confirmed: 600, scope: { control: 'cw-pitch', receiver: 0 },
} as ControlFeedback<number>;
const mockSpeedFeedback = {
  ...mockFeedback, confirmed: 12, scope: { control: 'keyer-speed', receiver: 0 },
} as ControlFeedback<number>;

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveCwProps: () => mockProps,
  getCwHandlers: () => mockHandlers,
  getBreakInDelayControlFeedback: () => mockFeedback,
  getCwPitchControlFeedback: () => mockPitchFeedback,
  getKeySpeedControlFeedback: () => mockSpeedFeedback,
}));

import CwPanel from '../CwPanel.svelte';

let components: ReturnType<typeof mount>[] = [];

function mountPanel(overrides?: Partial<typeof mockProps>) {
  if (overrides) Object.assign(mockProps, overrides);
  const syncFeedback = (feedback: ControlFeedback<number>, value: number) => Object.assign(feedback, {
    confirmed: Number.isSafeInteger(value) ? value : null,
    availability: Number.isSafeInteger(value) ? 'available' : 'unavailable',
    phase: Number.isSafeInteger(value) ? 'idle' : 'unavailable',
  });
  syncFeedback(mockPitchFeedback, mockProps.cwPitch);
  syncFeedback(mockSpeedFeedback, mockProps.keySpeed);
  const t = document.createElement('div');
  document.body.appendChild(t);
  const component = mount(CwPanel, { target: t });
  flushSync();
  components.push(component);
  return t;
}

  beforeEach(() => {
    components = [];
    Object.assign(mockProps, {
      cwPitch: 600, keySpeed: 12, breakIn: 0, breakInDelay: 0, breakInChoices: LEGACY_BREAK_IN,
      apfMode: 0, twinPeak: false, currentMode: 'CW',
      apfDisabled: false, tpfDisabled: false,
      hasCw: true, hasBreakIn: true, hasApf: true, hasTwinPeak: true,
      autoTuneAvailable: false, cwPitchDomain: null, keySpeedDomain: null,
      breakInDelaySteps: null,
    });
  Object.values(mockHandlers).forEach((fn) => fn.mockClear());
  Object.assign(mockFeedback, {
    confirmed: 64, target: null, requestedTarget: null, phase: 'idle', busy: false,
    availability: 'available', outcome: null, lifecycleId: null, transitionId: null,
  });
  Object.assign(mockPitchFeedback, {
    confirmed: 600, target: null, requestedTarget: null, phase: 'idle', busy: false,
    availability: 'available', outcome: null, lifecycleId: null, transitionId: null,
    sessionEpoch: 1, scope: { control: 'cw-pitch', receiver: 0 },
  });
  Object.assign(mockSpeedFeedback, {
    confirmed: 12, target: null, requestedTarget: null, phase: 'idle', busy: false,
    availability: 'available', outcome: null, lifecycleId: null, transitionId: null,
    sessionEpoch: 1, scope: { control: 'keyer-speed', receiver: 0 },
  });
});

afterEach(() => {
  components.forEach((c) => unmount(c));
  document.body.innerHTML = '';
});

describe('CwPanel component rendering', () => {
  it('mounts without errors', () => {
    const t = mountPanel();
    expect(t.querySelector('.panel-body')).not.toBeNull();
  });

  it('renders RX mode line with current mode', () => {
    const t = mountPanel();
    expect(t.querySelector('.cw-mode-value')?.textContent).toBe('CW');
  });

  it('renders CW Pitch control', () => {
    const t = mountPanel();
    const labels = Array.from(t.querySelectorAll('.vc-label'));
    expect(labels.some((el) => el.textContent === 'CW Pitch')).toBe(true);
  });

  it('renders Key Speed control', () => {
    const t = mountPanel();
    const labels = Array.from(t.querySelectorAll('.vc-label'));
    expect(labels.some((el) => el.textContent === 'Key Speed')).toBe(true);
    expect(t.querySelector('.vc-discrete')).not.toBeNull();
  });

  it('dispatches Key Speed through its Discrete facade binding', () => {
    vi.useFakeTimers();
    const t = mountPanel({ keySpeed: 12 });
    const control = t.querySelector<HTMLElement>('[aria-label="Key Speed"]')!;

    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    vi.advanceTimersByTime(50);

    expect(mockHandlers.onKeySpeedChange).toHaveBeenCalledExactlyOnceWith(13);
    vi.useRealTimers();
  });

  it('keeps rapid Key Speed keys on one debounce and uses the newest target', () => {
    vi.useFakeTimers();
    const t = mountPanel({ keySpeed: 12 });
    const control = t.querySelector<HTMLElement>('[aria-label="Key Speed"]')!;
    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    control.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    vi.advanceTimersByTime(50);
    expect(mockHandlers.onKeySpeedChange).toHaveBeenCalledExactlyOnceWith(14);
    vi.useRealTimers();
  });

  it('preserves immediate wheel requests for both controls', () => {
    const t = mountPanel({ cwPitch: 600, keySpeed: 12 });
    t.querySelector<HTMLElement>('[aria-label="CW Pitch"]')!
      .dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    t.querySelector<HTMLElement>('[aria-label="CW Pitch"]')!
      .dispatchEvent(new WheelEvent('wheel', { deltaY: -1, bubbles: true, cancelable: true }));
    t.querySelector<HTMLElement>('[aria-label="Key Speed"]')!
      .dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    t.querySelector<HTMLElement>('[aria-label="Key Speed"]')!
      .dispatchEvent(new WheelEvent('wheel', { deltaY: -1, bubbles: true, cancelable: true }));
    expect(mockHandlers.onCwPitchChange).toHaveBeenCalledExactlyOnceWith(605);
    expect(mockHandlers.onKeySpeedChange).toHaveBeenCalledExactlyOnceWith(13);
  });

  it('does not dispatch either CW scalar while mounting or unmounting', () => {
    mountPanel();
    unmount(components.pop()!);
    expect(mockHandlers.onCwPitchChange).not.toHaveBeenCalled();
    expect(mockHandlers.onKeySpeedChange).not.toHaveBeenCalled();
  });

  it('renders SEMI break-in button', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('button'));
    expect(buttons.some((b) => b.textContent?.trim() === 'SEMI')).toBe(true);
  });

  it('renders FULL break-in button', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('button'));
    expect(buttons.some((b) => b.textContent?.trim() === 'FULL')).toBe(true);
  });

  /* MOR-2729 — the break-in control offers exactly the profile's published
     choices; the hard-coded OFF/SEMI/FULL trio is gone. */
  it('FTX-1 lists OFF and ON only, and a click on ON dispatches set_break_in mode 1', () => {
    const t = mountPanel({
      breakInChoices: [{ value: 0, label: 'OFF' }, { value: 1, label: 'ON' }],
      breakIn: 0,
    });
    const labels = Array.from(t.querySelectorAll('button')).map((b) => b.textContent?.trim());
    expect(labels).toContain('OFF');
    expect(labels).toContain('ON');
    expect(labels).not.toContain('SEMI');
    expect(labels).not.toContain('FULL');
    findButton(t, 'ON').click();
    expect(mockHandlers.onBreakInModeChange).toHaveBeenCalledExactlyOnceWith(1);
  });

  it('IC-7300 keeps the published OFF / SEMI / FULL choices', () => {
    const t = mountPanel();
    const labels = Array.from(t.querySelectorAll('button')).map((b) => b.textContent?.trim());
    expect(labels).toContain('OFF');
    expect(labels).toContain('SEMI');
    expect(labels).toContain('FULL');
    findButton(t, 'FULL').click();
    expect(mockHandlers.onBreakInModeChange).toHaveBeenCalledExactlyOnceWith(2);
  });

  it('a radio publishing an empty break-in list (X6100, X6200) renders no break-in control', () => {
    const t = mountPanel({ breakInChoices: [] });
    const labels = Array.from(t.querySelectorAll('button')).map((b) => b.textContent?.trim());
    for (const label of ['OFF', 'SEMI', 'FULL', 'ON']) expect(labels).not.toContain(label);
  });

  /* MOR-2797 — the phone's break-in buttons get the same visible row label
     the Standard face's break-in row has: the bare OFF / ON choice labels
     read as "something is on", not as break-in. The literal English text is
     pinned, never `t(key)`. */
  it('FTX-1 renders the visible Break-in row label before the OFF / ON buttons', () => {
    const t = mountPanel({
      breakInChoices: [{ value: 0, label: 'OFF' }, { value: 1, label: 'ON' }],
      breakIn: 0,
    });
    const label = t.querySelector<HTMLElement>('[data-testid="cw-break-in-label"]')!;
    expect(label.textContent).toBe('Break-in');
    const row = label.closest('.toggle-row')!;
    const texts = Array.from(row.querySelectorAll('button')).map((b) => b.textContent?.trim());
    expect(texts).toContain('OFF');
    expect(texts).toContain('ON');
    expect(texts).not.toContain('SEMI');
    expect(label.compareDocumentPosition(findButton(t, 'OFF'))
      & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
  });

  it('renders no break-in row label when the radio publishes no break-in choices', () => {
    const t = mountPanel({ breakInChoices: [] });
    expect(t.querySelector('[data-testid="cw-break-in-label"]')).toBeNull();
  });

  // Item 1 (review 2026-09-27): no LEGACY_BREAK_IN_CHOICES fallback — against
  // the REAL toCwProps. Absent means an empty list means NO break-in control.
  it('a capabilities payload with no breakInChoices field gets no break-in choices (MOR-2729)', () => {
    const caps = { capabilities: ['cw', 'break_in'] } as unknown as Capabilities;
    expect(toCwProps(null, caps).breakInChoices).toEqual([]);
  });

  /* Item 3 (review 2026-09-27): while break-in is unread no button is lit or
     pressed; once read, the button of exactly that value is lit. */
  it('an unread break-in lights no break-in button and presses none (MOR-2729)', () => {
    const t = mountPanel({ breakIn: null });
    expect(Array.from(t.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'OFF')).toBeDefined();
    expect(t.querySelector('[data-active="true"]')).toBeNull();
    expect(t.querySelector('[aria-pressed="true"]')).toBeNull();
  });

  it('a read break-in lights exactly its own value: 0 lights OFF on the IC-7300 trio (MOR-2729)', () => {
    const t = mountPanel({ breakIn: 0 });
    expect(findButton(t, 'OFF').getAttribute('data-active')).toBe('true');
  });

  it('a read break-in lights exactly its own value: 1 lights ON on the FTX-1 pair (MOR-2729)', () => {
    const t = mountPanel({
      breakInChoices: [{ value: 0, label: 'OFF' }, { value: 1, label: 'ON' }],
      breakIn: 1,
    });
    expect(findButton(t, 'ON').getAttribute('data-active')).toBe('true');
  });

  it('renders APF button', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('button'));
    expect(buttons.some((b) => b.textContent?.trim() === 'APF')).toBe(true);
  });

  it('renders TPF (twin peak) button', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('button'));
    expect(buttons.some((b) => b.textContent?.trim() === 'TPF')).toBe(true);
  });

  it('does not render AUTO TUNE when RX-assisted correction is unavailable', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('button'));
    expect(buttons.some((b) => b.textContent?.trim() === 'AUTO TUNE')).toBe(false);
  });

  it('renders AUTO TUNE when RX-assisted correction is available and delegates exactly once', () => {
    const t = mountPanel({ autoTuneAvailable: true });
    findButton(t, 'AUTO TUNE').click();
    expect(mockHandlers.onAutoTune).toHaveBeenCalledTimes(1);
  });

  it('unmounts cleanly', () => {
    const t = mountPanel();
    const comp = components.pop()!;
    unmount(comp);
    expect(t.innerHTML).toBe('');
  });
});

describe('CwPanel CW pitch domain (MOR-1682)', () => {
  const stepPitch = (t: HTMLElement) => {
    t.querySelector<HTMLElement>('[aria-label="CW Pitch"]')!
      .dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    vi.advanceTimersByTime(50);
  };

  it('ranges and steps the pitch control by the profile exact domain (FTX-1: 300..1050, step 10)', () => {
    vi.useFakeTimers();
    const t = mountPanel({ cwPitchDomain: { min: 300, max: 1050, step: 10, origin: 300 } });
    const slider = t.querySelector<HTMLElement>('[aria-label="CW Pitch"][role="slider"]')!;
    expect(slider.getAttribute('aria-valuemin')).toBe('300');
    expect(slider.getAttribute('aria-valuemax')).toBe('1050');
    stepPitch(t);
    expect(mockHandlers.onCwPitchChange).toHaveBeenCalledExactlyOnceWith(610);
    vi.useRealTimers();
  });

  it('keeps the 5 Hz step for a legacy-domain radio (IC-7300 shape)', () => {
    vi.useFakeTimers();
    const t = mountPanel({ cwPitchDomain: { min: 300, max: 900, step: 5, origin: 300 } });
    stepPitch(t);
    expect(mockHandlers.onCwPitchChange).toHaveBeenCalledExactlyOnceWith(605);
    vi.useRealTimers();
  });

  it('keeps the 5 Hz step when the profile publishes no cw_pitch domain', () => {
    vi.useFakeTimers();
    const t = mountPanel({ cwPitchDomain: null });
    stepPitch(t);
    expect(mockHandlers.onCwPitchChange).toHaveBeenCalledExactlyOnceWith(605);
    vi.useRealTimers();
  });
});

describe('CwPanel key-speed domain (MOR-2475 F1)', () => {
  const slider = (t: HTMLElement) =>
    t.querySelector<HTMLElement>('[aria-label="Key Speed"][role="slider"]')!;

  it('ranges and steps the key-speed control by the profile domain', () => {
    vi.useFakeTimers();
    const t = mountPanel({ keySpeedDomain: { min: 5, max: 50, step: 1, origin: 5 } });
    expect(slider(t).getAttribute('aria-valuemin')).toBe('5');
    expect(slider(t).getAttribute('aria-valuemax')).toBe('50');
    slider(t).dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    vi.advanceTimersByTime(50);
    expect(mockHandlers.onKeySpeedChange).toHaveBeenCalledExactlyOnceWith(50);
    vi.useRealTimers();
  });

  it('keeps the 6..48 fallback when the profile publishes no key_speed domain', () => {
    vi.useFakeTimers();
    const t = mountPanel({ keySpeedDomain: null });
    expect(slider(t).getAttribute('aria-valuemin')).toBe('6');
    expect(slider(t).getAttribute('aria-valuemax')).toBe('48');
    slider(t).dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    vi.advanceTimersByTime(50);
    expect(mockHandlers.onKeySpeedChange).toHaveBeenCalledExactlyOnceWith(48);
    vi.useRealTimers();
  });
});

describe('CwPanel break-in delay table (MOR-6253)', () => {
  /** A published `controls.break_in_delay` lookup domain, in caps shape. */
  const tableDomain = (): ControlDomain => ({
    mapping: 'lookup',
    raw_min: 0, raw_max: 33, raw_step: 1, raw_origin: 0,
    display_min: exactDecimalInteger(30), display_max: exactDecimalInteger(3000),
    display_step: exactDecimalInteger(10), display_origin: exactDecimalInteger(30),
    display_unit: 'ms', quantization: 'reject', restoration: 'exact',
    lookup: [
      { raw: 0, display: exactDecimalInteger(30) },
      { raw: 1, display: exactDecimalInteger(50) },
      { raw: 2, display: exactDecimalInteger(100) },
      { raw: 3, display: exactDecimalInteger(150) },
      { raw: 4, display: exactDecimalInteger(200) },
      { raw: 5, display: exactDecimalInteger(250) },
      ...Array.from({ length: 28 }, (_, i) => ({
        raw: 6 + i, display: exactDecimalInteger((6 + i - 3) * 100),
      })),
    ],
  });
  const delaySteps = (controls: Record<string, ControlDomain>) => controlDisplaySteps(
    { capabilities: ['cw', 'break_in'], receivers: 1, controls } as unknown as Capabilities,
    'break_in_delay',
  );
  const delayInput = (t: HTMLElement) =>
    t.querySelector<HTMLInputElement>('[data-testid="cw-break-in-delay"]')!;
  const mountTable = (confirmedMs: number) => {
    Object.assign(mockFeedback, {
      confirmed: confirmedMs, target: null, requestedTarget: null,
      phase: 'idle', busy: false, availability: 'available', outcome: null,
    });
    return mountPanel({
      breakIn: 1, breakInDelaySteps: delaySteps({ break_in_delay: tableDomain() }),
    });
  };

  it('offers only the table codes on the slider and reads milliseconds', () => {
    const t = mountTable(200);
    const input = delayInput(t);
    expect(input.min).toBe('0');
    expect(input.max).toBe('33');
    expect(input.value).toBe('4');
    expect(input.getAttribute('aria-valuenow')).toBe('4');
    expect(input.getAttribute('aria-valuetext')).toContain('200 ms');
    expect(t.querySelector('[data-testid="cw-break-in-delay-value"]')?.textContent)
      .toContain('200 ms');
  });

  it('dispatches table milliseconds, so the confirmed state equals the request', () => {
    const t = mountTable(200);
    const input = delayInput(t);
    input.value = '8';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(mockHandlers.onBreakInDelayChange).not.toHaveBeenCalled();
    expect(t.querySelector('[data-testid="cw-break-in-delay-value"]')?.textContent)
      .toContain('500 ms');
    input.dispatchEvent(new Event('change', { bubbles: true }));
    expect(mockHandlers.onBreakInDelayChange).toHaveBeenCalledExactlyOnceWith(500);
  });

  it('keeps the confirmed delay after a failed request for a delay off the list (MOR-6306)', () => {
    Object.assign(mockFeedback, {
      confirmed: 200, target: null, requestedTarget: 120, phase: 'failed', busy: false,
      availability: 'available', transitionId: 'off-table', outcome: { phase: 'failed' },
    });
    const t = mountPanel({
      breakIn: 1, breakInDelaySteps: delaySteps({ break_in_delay: tableDomain() }),
    });
    const input = delayInput(t);
    expect(input.disabled).toBe(false);
    expect(input.value).toBe('4');
    expect(input.getAttribute('aria-valuetext')).toContain('Failed 120 ms; confirmed 200 ms');
  });

  it('keeps the 0..255 percent slider for a radio that publishes no domain (Icom)', () => {
    const t = mountPanel({ breakIn: 1, breakInDelaySteps: delaySteps({}) });
    const input = delayInput(t);
    expect(input.min).toBe('0');
    expect(input.max).toBe('255');
    expect(t.querySelector('[data-testid="cw-break-in-delay-value"]')?.textContent)
      .toContain('%');
  });
});

function findButton(t: HTMLElement, label: string): HTMLButtonElement {
  const buttons = Array.from(t.querySelectorAll('button'));
  const btn = buttons.find((b) => b.textContent?.trim() === label);
  if (!btn) throw new Error(`button ${label} not found`);
  return btn as HTMLButtonElement;
}

describe('CwPanel APF/TPF mode gating (MOR-492)', () => {
  it('enables the APF button when apfDisabled is false (CW) and forwards clicks', () => {
    const t = mountPanel({ currentMode: 'CW', apfDisabled: false });
    const apf = findButton(t, 'APF');
    expect(apf.disabled).toBe(false);
    apf.click();
    expect(mockHandlers.onApfChange).toHaveBeenCalled();
  });

  it('disables the APF button when apfDisabled is true and swallows clicks', () => {
    const t = mountPanel({ currentMode: 'USB', apfDisabled: true });
    const apf = findButton(t, 'APF');
    expect(apf.disabled).toBe(true);
    apf.click();
    expect(mockHandlers.onApfChange).not.toHaveBeenCalled();
  });

  it('enables the TPF button when tpfDisabled is false (RTTY) and forwards clicks', () => {
    const t = mountPanel({ currentMode: 'RTTY', tpfDisabled: false });
    const tpf = findButton(t, 'TPF');
    expect(tpf.disabled).toBe(false);
    tpf.click();
    expect(mockHandlers.onTwinPeakToggle).toHaveBeenCalled();
  });

  it('disables the TPF button when tpfDisabled is true and swallows clicks', () => {
    const t = mountPanel({ currentMode: 'USB', tpfDisabled: true });
    const tpf = findButton(t, 'TPF');
    expect(tpf.disabled).toBe(true);
    tpf.click();
    expect(mockHandlers.onTwinPeakToggle).not.toHaveBeenCalled();
  });
});

function vcValueFor(t: HTMLElement, label: string): string {
  const headers = Array.from(t.querySelectorAll('.vc-header'));
  const header = headers.find(
    (h) => h.querySelector('.vc-label')?.textContent === label,
  );
  if (!header) throw new Error(`ValueControl labeled "${label}" not found`);
  return header.querySelector('.vc-value')?.textContent ?? '';
}

/**
 * MOR-2658 — an unread pitch/speed renders EMPTY in its reserved slot:
 * never the '--- Hz' / '--- WPM' family, and never a unit without its
 * number. An empty slot fabricates nothing, so MOR-1409 A12 is satisfied
 * by empty, not by dashes. The HBar/Discrete renderers call the panel's
 * displayFn with Number.NaN for an unread value. Finite values render
 * exactly as before.
 */
describe('CwPanel — unread pitch/speed renders empty (MOR-2658)', () => {
  it('renders an empty CW Pitch slot for a non-finite pitch, never dashes or NaN', () => {
    const t = mountPanel({ cwPitch: Number.NaN });
    const value = vcValueFor(t, 'CW Pitch');
    expect(value).toBe('');
    expect(value).not.toContain('NaN');
    expect(value).not.toMatch(/-{2,}/);
  });

  it('renders an empty Key Speed slot for a non-finite speed, never dashes or NaN', () => {
    const t = mountPanel({ keySpeed: Number.NaN });
    const value = vcValueFor(t, 'Key Speed');
    expect(value).toBe('');
    expect(value).not.toContain('NaN');
    expect(value).not.toMatch(/-{2,}/);
  });

  it('still renders the real formatted values for finite pitch/speed', () => {
    const t = mountPanel({ cwPitch: 700, keySpeed: 25 });
    expect(vcValueFor(t, 'CW Pitch')).toBe('700 Hz');
    expect(vcValueFor(t, 'Key Speed')).toBe('25 WPM');
  });

  it('reserves the pitch/speed value slots structurally for unread and known alike', () => {
    const source = readFileSync('src/components-v2/panels/CwPanel.svelte', 'utf8');
    const rule = source.match(/\.cw-value-slot :global\(\.vc-value\) \{([^}]*)\}/)?.[1] ?? '';
    // MOR-2706: the reservation derives from the mounted profile's control
    // domain via the per-slot `--cw-value-min-width` inline custom property;
    // 6ch is the floor for a radio that publishes no domain.
    expect(rule, 'the pitch/speed values keep a reserved box')
      .toContain('min-width: var(--cw-value-min-width, 6ch)');
    // An empty inline-block collapses to zero height and, baseline-aligned,
    // pulls the row up (caught by the visual run) — the slot must keep one
    // line and stay out of the header's baseline alignment.
    expect(rule, 'an empty slot keeps its line height').toContain('min-height: 1lh');
    expect(rule, 'an empty slot leaves baseline alignment').toContain('align-self: center');
  });

  // MOR-2706: each value slot's reserved width derives from the profile's
  // published control domain — the widest text the readout can print is the
  // domain max in its own unit (FTX-1 cw_pitch 300..1050 → '1050 Hz' = 7ch;
  // the legacy fallback 300..900 → '900 Hz' = 6ch; key speed 6..48 →
  // '48 WPM' = 6ch), never a raised constant.
  const slotVar = (t: HTMLElement, index: number): string =>
    t.querySelectorAll<HTMLElement>('.cw-value-slot')[index]!
      .style.getPropertyValue('--cw-value-min-width');

  it('reserves the pitch slot for the FTX-1 cw_pitch max (1050 Hz = 7ch)', () => {
    const t = mountPanel({ cwPitchDomain: { min: 300, max: 1050, step: 10, origin: 300 } });
    expect(slotVar(t, 0)).toBe('7ch');
    expect('1050 Hz'.length).toBeLessThanOrEqual(7);
  });

  it('reserves the pitch slot for the Icom legacy max (900 Hz = 6ch) and the speed slot (48 WPM = 6ch)', () => {
    const t = mountPanel({ cwPitchDomain: null });
    expect(slotVar(t, 0)).toBe('6ch');
    expect('900 Hz'.length).toBeLessThanOrEqual(6);
    expect(slotVar(t, 1)).toBe('6ch');
    expect('48 WPM'.length).toBeLessThanOrEqual(6);
  });

  it('keeps the pitch reservation unchanged when a reading arrives (MOR-2706)', () => {
    const ftx1 = { min: 300, max: 1050, step: 10, origin: 300 } as const;
    const unread = mountPanel({ cwPitchDomain: ftx1, cwPitch: Number.NaN });
    expect(vcValueFor(unread, 'CW Pitch')).toBe('');
    const unreadWidth = slotVar(unread, 0);
    const read = mountPanel({ cwPitchDomain: ftx1, cwPitch: 1050 });
    expect(vcValueFor(read, 'CW Pitch')).toContain('1050');
    expect(slotVar(read, 0)).toBe(unreadWidth);
    expect(unreadWidth).toBe('7ch');
  });
});

describe('CwPanel Break-in Delay release gesture (MOR-1754)', () => {
  const delay = (t: HTMLElement) =>
    t.querySelector<HTMLInputElement>('[data-testid="cw-break-in-delay"]')!;

  it.each(['pointer', 'keyboard'] as const)(
    'shows draft input immediately and commits one bounded command on %s release',
    (gesture) => {
    const t = mountPanel({ breakIn: 1 });
    const input = delay(t);
    input.dispatchEvent(gesture === 'pointer'
      ? new PointerEvent('pointerdown', { bubbles: true })
      : new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    for (const value of ['80', '96', '111']) {
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    flushSync();
    expect(mockHandlers.onBreakInDelayChange).not.toHaveBeenCalled();
    expect(t.querySelector('[data-testid="cw-break-in-delay-value"]')?.textContent).toBe('44%');
    input.dispatchEvent(gesture === 'pointer'
      ? new PointerEvent('pointerup', { bubbles: true })
      : new KeyboardEvent('keyup', { key: 'ArrowRight', bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
    expect(mockHandlers.onBreakInDelayChange).toHaveBeenCalledExactlyOnceWith(111);
    },
  );

  it('cancels pointer and keyboard gestures without a trailing commit', () => {
    for (const event of [
      new Event('pointercancel', { bubbles: true }),
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    ]) {
      const t = mountPanel({ breakIn: 1 });
      const input = delay(t);
      input.value = '111';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(event);
      input.dispatchEvent(new Event('change', { bubbles: true }));
      flushSync();
      expect(input.value).toBe('64');
    }
    expect(mockHandlers.onBreakInDelayChange).not.toHaveBeenCalled();
  });

  it('disables the actual range when canonical feedback is unavailable', () => {
    Object.assign(mockFeedback, { confirmed: null, phase: 'unavailable', availability: 'unavailable' });
    const t = mountPanel({ breakIn: 1 });
    expect(delay(t).disabled).toBe(true);
    expect(delay(t).getAttribute('aria-valuetext')).toMatch(/unavailable/i);
  });
});

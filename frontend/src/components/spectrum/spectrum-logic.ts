/**
 * Pure logic extracted from SpectrumPanel.svelte for testability.
 */

// --- Axis helpers ---
/** MHz decimals that keep neighbouring axis ticks distinct (1 kHz at >= 1 kHz spacing). */
export function freqTickDecimals(tickSpacingHz: number): number {
  if (tickSpacingHz >= 1000) return 3;
  return Math.min(6, 3 + Math.ceil(Math.log10(1000 / Math.max(tickSpacingHz, 1))));
}

// --- Wheel tuning ---
const TAIL_MIN_PACKETS = 4;
const TAIL_RATIO = 0.75;
const TAIL_MIN_DROP_PX = 1;

type WheelRun = Readonly<{ start: number; lastY: number; length: number; tail: boolean }>;

type WheelState = Readonly<{
  phase: 'idle' | 'probe' | 'x' | 'y' | 'drop';
  time: number;
  sumX: number;
  sumY: number;
  run: WheelRun | null;
  residue: number;
  step: number;
}>;

export const idleWheel: WheelState = {
  phase: 'idle', time: -Infinity, sumX: 0, sumY: 0, run: null, residue: 0, step: 0,
};

export function startsWheelSequence(state: WheelState, time: number): boolean {
  return time - state.time >= 250;
}

export function wheelPacket(event: Pick<WheelEvent,
  'timeStamp' | 'deltaMode' | 'deltaX' | 'deltaY' | 'shiftKey' | 'ctrlKey' | 'metaKey' | 'altKey' | 'defaultPrevented'
> & { momentum?: unknown }) {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return null;
  const { deltaMode, timeStamp: time, shiftKey } = event;
  const scale = deltaMode === 0 ? 1 : deltaMode === 1 ? 40 : deltaMode === 2 ? 800 : NaN;
  const x = event.deltaX * scale;
  const y = event.deltaY * scale;
  if (!Number.isFinite(time) || !Number.isFinite(x) || !Number.isFinite(y) || (!x && !y)) return null;
  if (shiftKey) return { time, x: x || y, y: 0, shiftKey, notch: false };
  const notch = x === 0 && (deltaMode !== 0 || Math.abs(y) >= 32
    || (Math.abs(y) >= 4 && !Number.isInteger(y)));
  const momentum = typeof event.momentum === 'boolean' ? event.momentum : undefined;
  const trackDecay = momentum === undefined && deltaMode === 0 && Number.isInteger(y) && y !== 0;
  return { time, x, y, shiftKey, notch, momentum, trackDecay };
}

function advanceWheelRun(run: WheelRun | null, y: number): WheelRun {
  const size = Math.abs(y);
  // Any growth starts a new run: finger jitter and a slow push both grow, momentum does not.
  if (!run || run.lastY * y < 0 || size > Math.abs(run.lastY)) {
    return { start: size, lastY: y, length: 1, tail: false };
  }
  const length = run.length + 1;
  const tail = run.tail || (length >= TAIL_MIN_PACKETS && size <= run.start * TAIL_RATIO
    && run.start - size > TAIL_MIN_DROP_PX);
  return { start: run.start, lastY: y, length, tail };
}

export function advanceWheel(previous: WheelState, packet: NonNullable<ReturnType<typeof wheelPacket>>): WheelState {
  const { time, x, y, shiftKey, notch } = packet;
  const state = startsWheelSequence(previous, time) ? idleWheel : previous;
  const next = { ...state, time, step: 0 };
  if (state.phase === 'drop' || state.phase === 'x') return next;
  if (shiftKey) return { ...next, phase: 'x' };
  if (state.phase === 'y' && Math.abs(x) > Math.abs(y)) return next;
  next.run = packet.trackDecay ? advanceWheelRun(state.run, y) : null;
  const momentum = packet.momentum ?? next.run?.tail;
  const step = y > 0 ? -1 : 1;
  if (state.phase === 'y') {
    if (momentum) return next;
    if (notch) return { ...next, step };
    const residue = state.residue * y < 0 ? y : state.residue + y;
    return Math.abs(residue) >= 32 ? { ...next, residue: 0, step } : { ...next, residue };
  }
  const sumX = state.sumX + Math.abs(x);
  const sumY = state.sumY + Math.abs(y);
  if (sumX >= 6 && sumX > 1.5 * sumY) return { ...next, phase: 'x' };
  // Keep both axes for pan recognition, but count only deliberate pixels toward the first step.
  const residue = state.residue + (momentum ? 0 : Math.abs(y));
  if (!momentum && ((notch && sumX === 0) || (residue >= 32 && sumY >= 2.5 * sumX))) {
    return { ...next, phase: 'y', residue: 0, step };
  }
  return { ...next, phase: 'probe', sumX, sumY, residue };
}

// --- Drag helpers ---
export function getDragInterval(speed: number): number {
  if (speed > 600) return 700;
  if (speed > 200) return 400;
  return 200;
}

// --- Scope mode helpers ---
/**
 * CI-V wave-data modes where the radio owns the displayed window:
 * 1=FIX, 2=SCROLL-C, 3=SCROLL-F. The single client spelling of the
 * shared server fact RADIO_OWNED_WINDOW_SCOPE_MODES — see
 * contracts/scope-mode-families.json.
 */
export function isRadioOwnedWindowScope(mode: number | undefined): boolean {
  return mode === 1 || mode === 2 || mode === 3;
}
/**
 * Modes where the SPAN control is disabled and the EDGE number selects
 * the window instead: 1=FIX, 3=SCROLL-F. SPAN applies in 0=CTR and
 * 2=SCROLL-C (see isSpanApplicable in spectrum-toolbar-logic.ts).
 */
export function isSpanDisabledScope(mode: number | undefined): boolean {
  return mode === 1 || mode === 3;
}

// --- Native width helpers (MOR-4451) ---
/**
 * The radio's native scope width in Hz for an observed scope-span index.
 *
 * `span_choices_hz` already states FULL view widths (CENTER: 2 × the radio's
 * ±half-width preset — the server publishes view widths since #4565), so the
 * published value is returned unchanged: no client ×2. Null unless the span
 * reading is a known integer index into a non-empty choices list naming a
 * finite positive width.
 */
export function nativeWidthFromSpanChoice(
  choices: readonly number[] | undefined | null,
  reading: { status: string; value?: unknown } | undefined | null,
): number | null {
  if (reading?.status === 'known' && Number.isInteger(reading.value)
    && choices && (reading.value as number) >= 0
    && (reading.value as number) < choices.length) {
    const widthHz = choices[reading.value as number];
    if (Number.isFinite(widthHz) && widthHz > 0) return widthHz;
  }
  return null;
}

// --- Click-to-tune helpers ---
export function freqFromPixel(
  clientX: number,
  rectLeft: number,
  rectWidth: number,
  startFreq: number,
  spanHz: number,
): number {
  return startFreq + ((clientX - rectLeft) / rectWidth) * spanHz;
}

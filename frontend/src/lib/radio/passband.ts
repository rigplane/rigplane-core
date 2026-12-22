export type PassbandShift =
  | { readonly kind: 'none' }
  | { readonly kind: 'if-shift'; readonly hz: number }
  | { readonly kind: 'twin-pbt'; readonly innerHz: number; readonly outerHz: number };

export interface PassbandEdges {
  readonly lowHz: number;
  readonly highHz: number;
}

export interface Passband extends PassbandEdges {
  readonly legs: readonly [inner: PassbandEdges, outer: PassbandEdges] | null;
  readonly position: 'convention';
}

const SSB_AUDIO_CENTRE_HZ = 1500;
const SSB_PASSBAND_MODES = new Set(['USB', 'LSB', 'DATA-U', 'DATA-L']);
const SYMMETRIC_PASSBAND_MODES = new Set([
  'CW', 'CW-R', 'RTTY', 'RTTY-R', 'AM', 'AM-N', 'FM', 'FM-N', 'WFM',
  'DATA-FM', 'DATA-FM-N', 'C4FM-DN', 'C4FM-VW', 'DV',
]);
const RF_SYMMETRIC_MODES = new Set(['CW-U', 'CW-L', 'RTTY-U', 'RTTY-L', 'NFM', 'C4FM']);
const LOWER_AUDIO_MODES = new Set(['LSB', 'DATA-L', 'CW-L', 'RTTY-L']);

function passbandPlacement(mode: string, legacy = false): 'below' | 'centered' | 'above' {
  const name = mode.toUpperCase();
  if (name === 'LSB' || (!legacy && name === 'DATA-L')) return 'below';
  if (SYMMETRIC_PASSBAND_MODES.has(name) || (!legacy && RF_SYMMETRIC_MODES.has(name))) return 'centered';
  return 'above';
}

function passbandRfShiftHz(mode: string, audioShiftHz: number): number {
  return LOWER_AUDIO_MODES.has(mode.toUpperCase()) ? 0 - audioShiftHz : audioShiftHz;
}

function shiftedWindow(placement: ReturnType<typeof passbandPlacement>, widthHz: number, rfShiftHz: number): PassbandEdges {
  if (placement === 'below') return { lowHz: rfShiftHz - widthHz, highHz: rfShiftHz };
  if (placement === 'centered') return { lowHz: rfShiftHz - widthHz / 2, highHz: rfShiftHz + widthHz / 2 };
  return { lowHz: rfShiftHz, highHz: rfShiftHz + widthHz };
}

function shiftedPassbandWindow(mode: string, widthHz: number, audioShiftHz: number): PassbandEdges {
  if (SSB_PASSBAND_MODES.has(mode)) {
    const centreHz = SSB_AUDIO_CENTRE_HZ + audioShiftHz;
    const lowHz = Math.max(0, centreHz - widthHz / 2);
    const highHz = Math.max(0, centreHz + widthHz / 2);
    return LOWER_AUDIO_MODES.has(mode) ? { lowHz: 0 - highHz, highHz: 0 - lowHz } : { lowHz, highHz };
  }
  return shiftedWindow(passbandPlacement(mode), widthHz, passbandRfShiftHz(mode, audioShiftHz));
}

/**
 * IF shift and PBT use positive values for movement toward higher audio
 * frequencies. On LSB, DATA-L, CW-L and RTTY-L that moves the window toward
 * lower RF frequencies. Edges are RF offsets from the dial. An empty twin-PBT
 * overlap has highHz <= lowHz, with both legs still available.
 */
export function getPassbandEdgesHz(mode: string | null, widthHz: number | null, shift: PassbandShift): Passband | null {
  const name = mode?.trim().toUpperCase();
  if (!name || widthHz === null || !Number.isFinite(widthHz) || widthHz <= 0) return null;
  if (shift.kind === 'twin-pbt') {
    if (!Number.isFinite(shift.innerHz) || !Number.isFinite(shift.outerHz)) return null;
    const inner = shiftedPassbandWindow(name, widthHz, shift.innerHz);
    const outer = shiftedPassbandWindow(name, widthHz, shift.outerHz);
    return { lowHz: Math.max(inner.lowHz, outer.lowHz), highHz: Math.min(inner.highHz, outer.highHz),
      legs: [inner, outer], position: 'convention' };
  }
  const hz = shift.kind === 'if-shift' ? shift.hz : 0;
  if (!Number.isFinite(hz)) return null;
  return { ...shiftedPassbandWindow(name, widthHz, hz), legs: null, position: 'convention' };
}

/** Existing placement for callers supplying a single RF offset. */
export function getLegacyPassbandEdgesHz(mode: string, widthHz: number, rfShiftHz: number): PassbandEdges | null {
  return widthHz > 0 ? shiftedWindow(passbandPlacement(mode, true), widthHz, rfShiftHz) : null;
}

export function canResizeFromRightEdge(mode: string): boolean {
  return passbandPlacement(mode.trim()) !== 'below';
}

export function getFilterWidthFromRightEdgeHz(mode: string, audioShiftHz: number, rightEdgeHz: number): number | null {
  const name = mode.trim().toUpperCase();
  const placement = passbandPlacement(name);
  if (placement === 'below') return null;
  if (SSB_PASSBAND_MODES.has(name)) return (rightEdgeHz - (SSB_AUDIO_CENTRE_HZ + audioShiftHz)) * 2;
  return (rightEdgeHz - passbandRfShiftHz(name, audioShiftHz)) * (placement === 'centered' ? 2 : 1);
}

export function getFilterWidthFromLeftEdgeHz(mode: string, audioShiftHz: number, leftEdgeHz: number): number | null {
  if (passbandPlacement(mode.trim()) !== 'below') return null;
  return (-leftEdgeHz - (SSB_AUDIO_CENTRE_HZ + audioShiftHz)) * 2;
}

/**
 * Break-in delay table mapping shared by both CW UIs (MOR-6253).
 *
 * The FTX-1 publishes `controls.break_in_delay` as a `lookup` control
 * domain: raw codes 0..33 address the manual's delay table (00 = 30 ms …
 * 33 = 3000 ms), while state and the `set_break_in_delay` intent carry
 * milliseconds. Both `CwPanel` and `CwKeyerSurface` map between the two
 * through this module only — the decode/encode itself stays in
 * `control-domain.ts`, which this wraps. A radio publishing no usable
 * domain (every Icom) yields `null` everywhere, and callers keep their
 * exact today-behaviour.
 */

import { decodeControlDomain, encodeControlDomain } from '$lib/radio/control-domain';
import { exactDecimalInteger } from '$lib/types/exact-decimal';
import type { Capabilities, ControlDomain } from '$lib/types/capabilities';

/**
 * The published break-in delay table, or `null` when the caps payload
 * carries no usable one: absent, not a `lookup` mapping, or failing the
 * decode probe on its first raw point.
 */
export function breakInDelayDomainFromCaps(
  caps: Capabilities | null | undefined,
): ControlDomain | null {
  const control = caps?.controls?.break_in_delay;
  if (control === null || control === undefined || typeof control !== 'object') return null;
  if ((control as ControlDomain).mapping !== 'lookup') return null;
  const domain = control as ControlDomain;
  try {
    return decodeControlDomain(domain, domain.raw_min) === null ? null : domain;
  } catch {
    return null;
  }
}

/** Table milliseconds for a raw code, or `null` when off-table/unusable. */
export function breakInDelayMsForRaw(domain: ControlDomain, raw: number): number | null {
  try {
    const exact = decodeControlDomain(domain, raw);
    if (exact === null) return null;
    const ms = Number(exact);
    return Number.isSafeInteger(ms) ? ms : null;
  } catch {
    return null;
  }
}

/** Raw code for table milliseconds, or `null` when off-table/unusable. */
export function breakInDelayRawForMs(domain: ControlDomain, ms: unknown): number | null {
  if (typeof ms !== 'number' || !Number.isSafeInteger(ms)) return null;
  try {
    return encodeControlDomain(domain, exactDecimalInteger(ms));
  } catch {
    return null;
  }
}

/** Every table point in milliseconds, ascending — `[]` when unusable. */
export function breakInDelayStepsMs(domain: ControlDomain): number[] {
  const steps: number[] = [];
  for (let raw = domain.raw_min; raw <= domain.raw_max; raw += domain.raw_step) {
    const ms = breakInDelayMsForRaw(domain, raw);
    if (ms === null) return [];
    steps.push(ms);
  }
  return steps;
}

/** The readout text for table milliseconds — `''` keeps the unread slot empty. */
export function breakInDelayMsText(ms: number | null): string {
  return ms === null ? '' : `${ms} ms`;
}

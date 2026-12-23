import type { Capabilities } from '../types/capabilities';

/** The preamp steps offered to the tuned receiver, with their labels. */
export interface PreampChoices {
  values: number[];
  labels: Record<string, string>;
}

/**
 * MOR-6247: the preamp steps of the band group holding `freqHz`.
 *
 * A radio whose preamp command addresses a band group (the FTX-1: HF/50 MHz
 * IPO/AMP1/AMP2, VHF and UHF off/on) publishes one `preBandGroups` entry per
 * group, and the entry whose `[minHz, maxHz)` range holds the receiver's
 * tuned frequency names the steps it accepts. This is the one place that
 * choice is made: every preamp surface (the panel props, the semantic view
 * model, the keyboard cycle, the LCD status tokens) asks here, so a band
 * change in the live state re-derives the offered steps with no reload.
 *
 * Without a matching entry — no band groups (every other radio), or no
 * frequency known yet — the radio-wide `preValues`/`preLabels` apply,
 * exactly as before.
 */
export function preampChoicesFor(
  caps: Capabilities | null | undefined,
  freqHz: number | null | undefined,
): PreampChoices {
  const fallback: PreampChoices = {
    values: caps?.preValues ?? [],
    labels: caps?.preLabels ?? {},
  };
  if (!caps || typeof freqHz !== 'number' || !Number.isFinite(freqHz)) {
    return fallback;
  }
  const groups = Array.isArray(caps.preBandGroups) ? caps.preBandGroups : [];
  const group = groups.find((entry) => entry.minHz <= freqHz && freqHz < entry.maxHz);
  if (!group) return fallback;
  return { values: group.values, labels: group.labels ?? {} };
}

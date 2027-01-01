import { t } from './index';
import type { MessageKey } from './types';
import { VFO_EQUALIZE_DIRECTIONS, type VfoEqualizeDirection } from '../types/capabilities';

type NameOf<Key> = Key extends `core.tooltips.desktop.${infer Name}` ? Name : never;

/** Controls of the desktop window that carry an explanation on hover. */
export type ControlTooltipName = NameOf<MessageKey>;

/**
 * Hover text (`title`) of a control: what it does, its keyboard shortcut when
 * one is bound, and on a second line why it is unavailable right now
 * (MOR-6159). A refusal alone never tells the operator what the control is
 * for, so the reason adds to the explanation instead of replacing it.
 */
export function controlTooltip(
  name: ControlTooltipName,
  reason?: string | null,
  shortcut?: string | null,
): string {
  const text = t(`core.tooltips.desktop.${name}` as MessageKey);
  const withShortcut = shortcut ? `${text} (${shortcut})` : text;
  return reason ? `${withShortcut}\n${reason}` : withShortcut;
}

/** Server's `vfoEqualizeDirection` to the text that names that copy direction. */
const VFO_EQUALIZE_TOOLTIPS: Readonly<Record<VfoEqualizeDirection, ControlTooltipName>> = {
  selected_to_other: 'vfoEqualizeSelected',
  a_to_b: 'vfoEqualizeAToB',
  main_to_sub: 'vfoEqualizeMainToSub',
};

/** The A=B / M=S text; a direction the page does not know claims none. */
export function vfoEqualizeTooltip(direction: string | undefined, reason?: string | null): string {
  const known = VFO_EQUALIZE_DIRECTIONS.find((candidate) => candidate === direction);
  return controlTooltip(known ? VFO_EQUALIZE_TOOLTIPS[known] : 'vfoEqualize', reason);
}

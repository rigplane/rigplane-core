/**
 * VFO adapter — derives VFO view-model props from runtime state.
 *
 * Call inside a $derived() block for reactivity.
 */

import { runtime } from '../frontend-runtime';
import { toVfoProps, toVfoOpsProps } from '../props/panel-props';
import type { VfoStateProps, VfoOpsProps } from '../props/panel-props';
import { vfoEqualizeTooltip } from '$lib/i18n/control-tooltip';

export function deriveMainVfo(): VfoStateProps {
  return toVfoProps(runtime.state, 'main');
}

export function deriveSubVfo(): VfoStateProps {
  return toVfoProps(runtime.state, 'sub');
}

export function deriveVfoOps(): VfoOpsProps {
  return toVfoOpsProps(runtime.state, runtime.caps);
}

/** Hover text of A=B / M=S, naming the side this radio overwrites (MOR-6159). */
export function deriveVfoEqualizeTooltip(reason?: string | null): string {
  return vfoEqualizeTooltip(runtime.caps?.vfoEqualizeDirection, reason);
}

/**
 * Frequency-entry authority for the radio header (MOR-6727 extraction).
 *
 * Pure functions over the producer shapes (`ServerState`,
 * `Capabilities`, the control-session snapshot, the view model): whether
 * the frequency-entry dialog may open for a VFO target, and whether an
 * opened capture still matches the live radio authority. `SemanticRadioSurfaces`
 * calls these with its live runtime values; the behaviour below is the
 * behaviour the surface always had, plus the unreported-link cases.
 *
 * A link whose profile says the radio's own panel changes never reach
 * Core (`capabilities.frontPanelVfoChangeUnreported`, e.g. the Xiegu
 * G7250 over LAN) accepts a KEPT selection — observed and available,
 * fresh or stale — and opens the entry with NO selection when there is
 * none: the submit then rides the receiver-level write (`set_freq`,
 * resolved by the radio's own probe), which needs no A/B identity.
 */
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';
import type { RadioViewModel, ReceiverId, VfoSlot } from '../../../semantic/radio-view-model';
import { getFieldStatus } from '$lib/state/field-status';

export interface FrequencyEntryTarget {
  receiver: ReceiverId;
  slot: VfoSlot;
}

export type FrequencyEntryCapture = Readonly<{
  target: FrequencyEntryTarget;
  expectedActiveSlot?: 'A' | 'B';
  providerGeneration: number;
  sessionEpoch: number;
  topologyId: string;
}>;

/** Whether the dialog may open at all for a frequency-entry target. */
export function unreportedLinkFrequencyEntrySupported(
  caps: Capabilities | null | undefined,
): boolean {
  return caps?.vfoScheme === 'ab'
    && caps.receivers === 1
    && caps.frontPanelVfoChangeUnreported === true;
}

/**
 * The last known A/B selection (MOR-6727): the kept
 * `receiver.<rx>.vfo.active_slot` letter while it is observed and usable
 * (fresh, or stale-but-still-carried). `null` while the selection is truly
 * unknown, so callers never invent a letter. The caller decides which
 * links may show it (the unreported-link flag): this only reads the fact.
 */
export function retainedVfoSlot(state: ServerState | null): 'A' | 'B' | null {
  const slot = state?.main?.activeSlot;
  const status = getFieldStatus(state, 'main.activeSlot');
  return status?.observed === true
    && (status.availability === 'available' || status.availability === 'stale')
    && (slot === 'A' || slot === 'B')
    ? slot
    : null;
}

function selectionKnown(state: ServerState | null): 'A' | 'B' | null {
  const activeSlot = state?.main?.activeSlot;
  const slotStatus = getFieldStatus(state, 'main.activeSlot');
  // A kept selection on an unreported link stays FRESH (MOR-6727: the
  // backend never ages it), so the FRESH read below already carries the
  // kept letter; the write path refuses anything else, exactly as before.
  if (
    slotStatus?.observed !== true
    || slotStatus.freshness !== 'fresh'
    || slotStatus.availability !== 'available'
    || (activeSlot !== 'A' && activeSlot !== 'B')
  ) return null;
  return activeSlot;
}

export function resolveFrequencyEntryCapture(
  state: ServerState | null,
  caps: Capabilities | null,
  session: ControlSessionSnapshot,
  model: RadioViewModel | null,
  target: FrequencyEntryTarget,
  options: {
    directFrequencyEntrySupported: boolean;
    receiverFrequencyEntrySupported: boolean;
  },
): FrequencyEntryCapture | null {
  const stateGeneration = state?.providerGeneration;
  if (
    state == null || caps == null || session.state !== 'connected'
    || !Number.isSafeInteger(stateGeneration)
    || stateGeneration !== caps.providerGeneration
    || model === null
  ) return null;
  const candidateExists = model.vfos.some((candidate) => candidate.receiver === target.receiver
    && candidate.slot.kind === target.slot.kind
    && (candidate.slot.kind !== 'slotted' || (target.slot.kind === 'slotted'
      && candidate.slot.id === target.slot.id)));
  if (!candidateExists) return null;
  const unreportedLink = unreportedLinkFrequencyEntrySupported(caps);
  let expectedActiveSlot: 'A' | 'B' | undefined;
  if (target.slot.kind === 'slotted') {
    if (target.receiver !== 'MAIN'
      || !(options.directFrequencyEntrySupported || unreportedLink)) return null;
    const known = selectionKnown(state);
    if (known !== null) {
      expectedActiveSlot = known;
    } else if (!unreportedLink) {
      return null;
    }
    // An unreported link with no known selection opens a receiver-level
    // capture (no `expectedActiveSlot`): the submit rides `set_freq`.
  } else if (
    target.slot.kind === 'relative' && target.slot.role === 'selected'
    && target.receiver === 'MAIN' && unreportedLink
  ) {
    // The one readout of an unreported link: receiver-level authority.
  } else if (target.slot.kind !== 'unslotted'
    || (caps.vfoScheme !== 'main_sub' && caps.vfoScheme !== 'single')) return null;
  return Object.freeze({
    target: Object.freeze({
      receiver: target.receiver,
      slot: Object.freeze({ ...target.slot }),
    }),
    expectedActiveSlot,
    providerGeneration: stateGeneration as number,
    sessionEpoch: session.epoch,
    topologyId: model.topologyId,
  });
}

export function frequencyEntryCaptureAuthorityValid(
  state: ServerState | null,
  caps: Capabilities | null,
  session: ControlSessionSnapshot,
  model: RadioViewModel | null,
  capture: FrequencyEntryCapture,
): boolean {
  const baseMatches = session.state === 'connected' && session.epoch === capture.sessionEpoch
    && state?.providerGeneration === capture.providerGeneration
    && caps?.providerGeneration === capture.providerGeneration
    && model?.topologyId === capture.topologyId
    && model.vfos.some((candidate) => candidate.receiver === capture.target.receiver
      && candidate.slot.kind === capture.target.slot.kind
      && (candidate.slot.kind !== 'slotted' || (capture.target.slot.kind === 'slotted'
        && candidate.slot.id === capture.target.slot.id)));
  if (!baseMatches || caps == null || state == null) return false;
  if (capture.target.slot.kind === 'unslotted') {
    return caps.vfoScheme === 'main_sub' || caps.vfoScheme === 'single';
  }
  const unreportedLink = unreportedLinkFrequencyEntrySupported(caps);
  if (
    (capture.target.slot.kind === 'relative'
      && capture.target.slot.role === 'selected'
      && capture.target.receiver === 'MAIN'
      && capture.expectedActiveSlot === undefined)
    || (capture.target.slot.kind === 'slotted'
      && capture.target.receiver === 'MAIN'
      && capture.expectedActiveSlot === undefined)
  ) {
    // Receiver-level capture on an unreported link: no A/B identity to
    // match, only the link shape that admitted it.
    return unreportedLink && caps.receivers === 1 && caps.vfoScheme === 'ab';
  }
  if (capture.target.slot.kind !== 'slotted' || capture.target.receiver !== 'MAIN') return false;
  const activeSlot = state.main?.activeSlot;
  const slotStatus = getFieldStatus(state, 'main.activeSlot');
  return caps.capabilities.includes('vfo_freq_direct')
    && caps.receivers === 1 && caps.vfoScheme === 'ab'
    && slotStatus?.observed === true && slotStatus.freshness === 'fresh'
    && slotStatus.availability === 'available'
    && activeSlot === capture.expectedActiveSlot;
}

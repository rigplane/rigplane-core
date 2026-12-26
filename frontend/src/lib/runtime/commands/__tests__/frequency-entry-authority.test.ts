/**
 * MOR-6727 — direct frequency entry on a link that cannot re-report the
 * radio's own panel changes (G7250 over LAN), from the producer shapes.
 *
 * The adapter-built cases use the byte-faithful server captures
 * (`G7250_STATE`, `G7250_CAPABILITIES`); the one field the capture predates
 * — `Caps.frontPanelVfoChangeUnreported`, which the server emits at HEAD
 * for this link — is added by spreading the fixture, and the kept-selection
 * variant adds exactly the `main.activeSlot` leaf the server publishes
 * after an ACKed select (FRESH, never expiring on this link). The slotted
 * cases use the repo's typed `withReceiverIndicators` builder with the
 * same state/caps/session triple. No hand-made dicts anywhere.
 *
 * jsdom asserts the open/authority decisions. It cannot prove the absence
 * of a visual overlap — that is the real-browser e2e geometry run.
 */
import { describe, expect, it } from 'vitest';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';
import { validateRadioViewModel, type RadioViewModel } from '../../../../semantic/radio-view-model';
import { topologyFixtures } from '../../../../semantic/fixtures/topologies';
import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
import { G7250_CAPABILITIES, G7250_STATE } from '$lib/runtime/adapters/__tests__/fixtures/g7250-profile';
import {
  frequencyEntryCaptureAuthorityValid,
  resolveFrequencyEntryCapture,
  type FrequencyEntryTarget,
} from '../frequency-entry-authority';

const SESSION = { state: 'connected' as const, epoch: 7 } as ControlSessionSnapshot;

// The link the profile declares: panel changes never reach Core.
const LAN_CAPS: Capabilities = {
  ...G7250_CAPABILITIES,
  frontPanelVfoChangeUnreported: true,
  providerGeneration: G7250_STATE.providerGeneration,
};

const DIRECT_CAPS: Capabilities = {
  ...LAN_CAPS,
  capabilities: [...LAN_CAPS.capabilities, 'vfo_freq_direct'],
};

function options(direct: boolean, receiver: boolean) {
  return { directFrequencyEntrySupported: direct, receiverFrequencyEntrySupported: receiver };
}

function selectedTarget(): FrequencyEntryTarget {
  return { receiver: 'MAIN', slot: { kind: 'relative', role: 'selected' } };
}

/** The same state with the backend's kept selection (MOR-6727). */
function stateWithKeptSelection(letter: 'A' | 'B', freshness: 'fresh' | 'stale' = 'fresh'): ServerState {
  const state = structuredClone(G7250_STATE);
  state.main.activeSlot = letter;
  const fieldStatus = state.fieldStatus ?? {};
  const status = fieldStatus['main.activeSlot'];
  fieldStatus['main.activeSlot'] = {
    ...status,
    observed: true,
    freshness,
    availability: 'available',
  };
  state.fieldStatus = fieldStatus;
  return state;
}

describe('MOR-6727 frequency entry on an unreported link', () => {
  it('opens the one readout with receiver-level authority while the selection is unknown', () => {
    const model = toRadioViewModel(G7250_STATE, LAN_CAPS);
    expect(model).not.toBeNull();
    const capture = resolveFrequencyEntryCapture(
      G7250_STATE, LAN_CAPS, SESSION, model, selectedTarget(), options(false, false),
    );
    // No A/B identity is invented: the capture carries no expected slot…
    expect(capture?.expectedActiveSlot).toBeUndefined();
    // …and the dialog may proceed: the submit rides the receiver-level write.
    expect(capture !== null
      && frequencyEntryCaptureAuthorityValid(G7250_STATE, LAN_CAPS, SESSION, model, capture)).toBe(true);
  });

  it('a link that CAN re-read the selection refuses the same target', () => {
    const reReadable: Capabilities = { ...LAN_CAPS, frontPanelVfoChangeUnreported: false };
    const model = toRadioViewModel(G7250_STATE, reReadable);
    expect(model).not.toBeNull();
    expect(resolveFrequencyEntryCapture(
      G7250_STATE, reReadable, SESSION, model, selectedTarget(), options(false, false),
    )).toBeNull();
  });

  it('a kept selection still opens without inventing slot authority', () => {
    const kept = stateWithKeptSelection('A');
    const model = toRadioViewModel(kept, LAN_CAPS);
    expect(model).not.toBeNull();
    const capture = resolveFrequencyEntryCapture(
      kept, LAN_CAPS, SESSION, model, selectedTarget(), options(false, false),
    );
    expect(capture?.expectedActiveSlot).toBeUndefined();
    expect(capture !== null
      && frequencyEntryCaptureAuthorityValid(kept, LAN_CAPS, SESSION, model, capture)).toBe(true);
  });

  it('a generation change invalidates an opened capture', () => {
    const model = toRadioViewModel(G7250_STATE, LAN_CAPS);
    const capture = resolveFrequencyEntryCapture(
      G7250_STATE, LAN_CAPS, SESSION, model, selectedTarget(), options(false, false),
    );
    expect(capture).not.toBeNull();
    const moved = { ...G7250_STATE, providerGeneration: (G7250_STATE.providerGeneration ?? 0) + 1 };
    expect(frequencyEntryCaptureAuthorityValid(moved, LAN_CAPS, SESSION, model, capture!)).toBe(false);
  });
});

/** A typed single-receiver A/B view model (the repo's own fixture builder). */
function slottedModel(): RadioViewModel {
  return validateRadioViewModel(topologyFixtures['1/ab']);
}

describe('MOR-6727 slotted targets (kept selection as slot authority)', () => {
  it('a slotted target with a kept selection carries the slot authority', () => {
    const kept = stateWithKeptSelection('B');
    const model = slottedModel();
    const target: FrequencyEntryTarget = { receiver: 'MAIN', slot: { kind: 'slotted', id: 'B' } };
    const capture = resolveFrequencyEntryCapture(
      kept, DIRECT_CAPS, SESSION, model, target, options(true, false),
    );
    expect(capture?.expectedActiveSlot).toBe('B');
    expect(capture !== null
      && frequencyEntryCaptureAuthorityValid(kept, DIRECT_CAPS, SESSION, model, capture)).toBe(true);
  });

  it('a stale kept selection opens receiver-level, never a slot claim', () => {
    const kept = stateWithKeptSelection('B', 'stale');
    const model = slottedModel();
    const target: FrequencyEntryTarget = { receiver: 'MAIN', slot: { kind: 'slotted', id: 'B' } };
    const capture = resolveFrequencyEntryCapture(
      kept, DIRECT_CAPS, SESSION, model, target, options(true, false),
    );
    // The dialog still opens (the kept letter names the VFO), but the
    // write path refuses a stale match — so no slot authority is claimed
    // and the submit rides the receiver-level write.
    expect(capture?.expectedActiveSlot).toBeUndefined();
    expect(capture !== null
      && frequencyEntryCaptureAuthorityValid(kept, DIRECT_CAPS, SESSION, model, capture)).toBe(true);
  });

  it('a re-readable link refuses a slotted target without a FRESH selection', () => {
    const reReadable: Capabilities = {
      ...DIRECT_CAPS,
      frontPanelVfoChangeUnreported: false,
    };
    const model = slottedModel();
    const target: FrequencyEntryTarget = { receiver: 'MAIN', slot: { kind: 'slotted', id: 'B' } };
    expect(resolveFrequencyEntryCapture(
      G7250_STATE, reReadable, SESSION, model, target, options(true, false),
    )).toBeNull();
  });
});

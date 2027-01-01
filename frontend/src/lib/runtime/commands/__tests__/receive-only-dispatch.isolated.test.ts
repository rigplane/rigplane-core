/**
 * MOR-7061 — the shared dispatch path on a receive-only radio.
 *
 * With `receiveOnly: true` no tuning, band, mode, filter, receiver/VFO or
 * memory-recall intent leaves the page: nothing is sent, no lifecycle is
 * begun (so no pending badge and no failure message can surface), and the
 * result reports the send as not accepted. Every other intent dispatches
 * exactly as before, as does every intent without the key.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const h = vi.hoisted(() => ({
  caps: {
    capabilities: ['scope', 'audio', 'tx', 'dual_rx'],
    stateContractVersion: 1,
    providerGeneration: 0,
  } as Record<string, unknown> | null,
  sendCommand: vi.fn((_name: string, _params: Record<string, unknown>, _id?: string) => true),
}));

vi.mock('$lib/transport/ws-client', () => ({
  getControlSession: vi.fn(() => ({ state: 'connected', epoch: 31 })),
  onCommandDelivery: vi.fn(() => () => undefined),
  onControlSessionTransition: vi.fn(() => () => undefined),
  sendCommand: h.sendCommand,
}));

vi.mock('$lib/stores/radio.svelte', () => ({
  getActiveReceiver: vi.fn(() => null),
  getRadioState: vi.fn(() => null),
  isRadioFieldAvailable: vi.fn(() => false),
  patchActiveReceiver: vi.fn(),
  patchRadioState: vi.fn(),
  patchReceiver: vi.fn(),
}));

vi.mock('$lib/state/field-status', () => ({
  getFieldStatus: vi.fn(() => undefined),
  isFieldAvailable: vi.fn(() => false),
  isFieldFreshlyObserved: vi.fn(() => false),
}));

vi.mock('$lib/stores/capabilities.svelte', () => ({
  getCapabilities: vi.fn(() => h.caps),
  capabilitiesMatchGeneration: vi.fn(() => false),
  getControlRange: vi.fn(() => null),
}));

import { getCommandLifecycle } from '$lib/stores/commands.svelte';
import { dispatchRadioIntentWithResult, type RadioIntent } from '../radio-intents';

const TUNING_INTENTS: RadioIntent[] = [
  { name: 'set_freq', params: { freq: 14195000, receiver: 0 } },
  {
    name: 'set_vfo_freq',
    params: { freq: 14195000, receiver: 0, slot: 'A', expected_active_slot: 'A', provider_generation: 0 },
  },
  { name: 'set_band', params: { band: 1 } },
  { name: 'set_mode', params: { mode: 'USB', receiver: 0 } },
  { name: 'set_filter', params: { filter: 1, receiver: 0 } },
  { name: 'set_vfo', params: { vfo: 'MAIN' } },
  { name: 'set_memory_mode', params: { channel: 5 } },
  { name: 'memory_to_vfo', params: { channel: 5 } },
];

const KEPT_INTENTS: RadioIntent[] = [
  { name: 'set_af_level', params: { level: 0.5, receiver: 0 } },
  { name: 'set_squelch', params: { level: 3, receiver: 0 } },
  { name: 'set_scope_mode', params: { mode: 0 } },
  { name: 'memory_clear', params: { channel: 5 } },
];

beforeEach(() => {
  h.sendCommand.mockClear();
  h.caps = {
    capabilities: ['scope', 'audio', 'tx', 'dual_rx'],
    stateContractVersion: 1,
    providerGeneration: 0,
  };
});

describe('receive-only dispatch (MOR-7061)', () => {
  it('sends no tuning intent with the key and begins no lifecycle', () => {
    h.caps = { ...h.caps, receiveOnly: true };
    for (const intent of TUNING_INTENTS) {
      const result = dispatchRadioIntentWithResult(intent);
      expect(h.sendCommand).not.toHaveBeenCalled();
      expect(result.transportAccepted).toBe(false);
      expect(result.lifecycle.status).toBe('cancelled');
      expect(result.lifecycle.error).toBeUndefined();
      expect(getCommandLifecycle(result.lifecycle.id, result.lifecycle.originalEpoch)).toBeUndefined();
    }
  });

  it('dispatches every other intent with the key exactly as before', () => {
    h.caps = { ...h.caps, receiveOnly: true };
    for (const intent of KEPT_INTENTS) {
      const result = dispatchRadioIntentWithResult(intent);
      expect(h.sendCommand).toHaveBeenCalledTimes(1);
      expect(h.sendCommand).toHaveBeenLastCalledWith(intent.name, intent.params, result.lifecycle.id);
      expect(result.transportAccepted).toBe(true);
      h.sendCommand.mockClear();
    }
  });

  it('dispatches tuning intents as before without the key', () => {
    for (const intent of TUNING_INTENTS) {
      const result = dispatchRadioIntentWithResult(intent);
      expect(h.sendCommand).toHaveBeenCalledTimes(1);
      expect(result.transportAccepted).toBe(true);
      h.sendCommand.mockClear();
    }
  });

  it('still rejects an invalid envelope with the key', () => {
    h.caps = { ...h.caps, receiveOnly: true };
    expect(() => dispatchRadioIntentWithResult({ name: 'set_freq', params: { freq: 1.5, receiver: 0 } }))
      .toThrow(TypeError);
    expect(h.sendCommand).not.toHaveBeenCalled();
  });
});

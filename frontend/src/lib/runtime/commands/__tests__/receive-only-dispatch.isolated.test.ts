/**
 * MOR-7061 — the shared dispatch path on a receive-only radio.
 *
 * With `receiveOnly: true` every radio-state write is dropped at the one
 * funnel every path shares: nothing is sent, no lifecycle is begun (so no
 * pending badge and no failure message can surface), and the result reports
 * the send as not accepted. Only the pass set goes through unchanged: the
 * stops (`scan_stop`, the tuner-off `set_tuner_status`) and the
 * server-owned `set_monitor_mute`. Without the key every intent dispatches
 * exactly as before.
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

/** A spread of writes Core refuses on the receive-only profile: tuning,
 *  band/mode/filter, receiver/VFO, memory, scope viewport, RF/DSP chain. */
const DROPPED_INTENTS: RadioIntent[] = [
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
  { name: 'memory_clear', params: { channel: 5 } },
  { name: 'set_af_level', params: { level: 0.5, receiver: 0 } },
  { name: 'set_squelch', params: { level: 3, receiver: 0 } },
  { name: 'set_scope_mode', params: { mode: 0 } },
  { name: 'switch_scope_receiver', params: { receiver: 1 } },
  { name: 'set_dual_watch', params: { on: true } },
  { name: 'set_split', params: { on: true } },
  { name: 'set_rit_frequency', params: { freq: 100 } },
  { name: 'set_vox', params: { on: true } },
  { name: 'set_break_in', params: { mode: 1 } },
  { name: 'vfo_swap', params: {} },
  { name: 'cw_auto_tune', params: {} },
  // The tuner-ON actuation arms transmission: a write like any other.
  { name: 'set_tuner_status', params: { value: 2 } },
];

/** The pass set: stops, and the server-owned mute that writes no frame. */
const PASS_INTENTS: RadioIntent[] = [
  { name: 'scan_stop', params: {} },
  { name: 'set_monitor_mute', params: { on: true } },
  // The tuner-off release passes; the arming values above do not.
  { name: 'set_tuner_status', params: { value: 0 } },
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
  it('sends no radio-state write with the key and begins no lifecycle', () => {
    h.caps = { ...h.caps, receiveOnly: true };
    for (const intent of DROPPED_INTENTS) {
      const result = dispatchRadioIntentWithResult(intent);
      expect(h.sendCommand).not.toHaveBeenCalled();
      expect(result.transportAccepted).toBe(false);
      expect(result.lifecycle.status).toBe('cancelled');
      expect(result.lifecycle.error).toBeUndefined();
      expect(getCommandLifecycle(result.lifecycle.id, result.lifecycle.originalEpoch)).toBeUndefined();
    }
  });

  it('passes stops and the server-owned mute with the key exactly as before', () => {
    h.caps = { ...h.caps, receiveOnly: true };
    for (const intent of PASS_INTENTS) {
      const result = dispatchRadioIntentWithResult(intent);
      expect(h.sendCommand).toHaveBeenCalledTimes(1);
      expect(h.sendCommand).toHaveBeenLastCalledWith(intent.name, intent.params, result.lifecycle.id);
      expect(result.transportAccepted).toBe(true);
      h.sendCommand.mockClear();
    }
  });

  it('dispatches writes as before without the key', () => {
    for (const intent of [...DROPPED_INTENTS, ...PASS_INTENTS]) {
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

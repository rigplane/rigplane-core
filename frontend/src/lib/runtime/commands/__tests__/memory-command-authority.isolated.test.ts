import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';

const h = vi.hoisted(() => ({
  state: null as ServerState | null,
  caps: null as Capabilities | null,
  calls: [] as Array<{ name: string; params: Record<string, unknown>; id: string; extraArgs: unknown[] }>,
  throwOnCall: 0,
}));

vi.mock('$lib/stores/radio.svelte', () => ({
  getRadioState: () => h.state,
  getActiveReceiver: () => h.state?.active === 'SUB' ? h.state.sub : h.state?.main,
}));
vi.mock('$lib/stores/capabilities.svelte', () => ({
  getCapabilities: () => h.caps,
  capabilitiesMatchGeneration: (generation: number) => generation === h.caps?.providerGeneration,
  getControlRange: () => null,
}));
vi.mock('$lib/state/field-status', () => ({
  getFieldStatus: (state: ServerState | null, path: string) => state?.fieldStatus?.[path],
  isFieldAvailable: (state: ServerState | null, path: string) => state?.fieldStatus?.[path]?.availability === 'available',
}));
vi.mock('$lib/transport/ws-client', () => ({
  getControlSession: () => ({ state: 'connected', epoch: 7 }),
  onCommandDelivery: () => () => undefined,
  onControlSessionTransition: () => () => undefined,
  sendCommand: (name: string, params: Record<string, unknown>, id: string, ...extraArgs: unknown[]) => {
    if (h.throwOnCall === h.calls.length + 1) throw new Error('injected dispatcher failure');
    h.calls.push({ name, params, id, extraArgs });
    return true;
  },
}));
vi.mock('$lib/runtime/frontend-runtime', () => ({ runtime: {} }));
vi.mock('$lib/audio/audio-manager', () => ({ audioManager: {} }));
vi.mock('$lib/stores/tuning.svelte', () => ({ getTuningStep: () => 1_000 }));
// MOR-5872: `memoryTagLeave()` resolves its label through the i18n runtime;
// the key itself is what this file pins.
vi.mock('$lib/i18n', () => ({ t: (key: string) => key }));

import {
  dispatchKeyboardRadioAction, getMemoryActionState, makeMemoryHandlers, memoryTagLeave,
  requestRadioClear, requestRadioStore, resetTuningSourceToggleForTests,
} from '../panel-commands';
import { acknowledgeCommand, failCommand, getCommandLifecycles, resetCommandLifecycle } from '$lib/stores/commands.svelte';

const fresh = { storePath: 'x', observed: true, freshness: 'fresh', availability: 'available' } as const;

function state(scheme: Capabilities['vfoScheme'] = 'main_sub'): ServerState {
  const receiver = { freqHz: 14_074_000, mode: 'USB', activeSlot: 'A', vfoA: { freqHz: 14_074_000, mode: 'USB' } };
  const fieldStatus: Record<string, typeof fresh> = {
    active: fresh, 'main.activeSlot': fresh, 'main.vfoA.freqHz': fresh, 'main.vfoA.mode': fresh,
    'main.freqHz': fresh, 'main.mode': fresh, 'sub.activeSlot': fresh, 'sub.vfoA.freqHz': fresh, 'sub.vfoA.mode': fresh,
    'sub.freqHz': fresh, 'sub.mode': fresh,
  };
  return { stateContractVersion: 1, providerGeneration: 7, active: 'MAIN', main: receiver, sub: receiver, fieldStatus } as unknown as ServerState;
}

function caps(scheme: Capabilities['vfoScheme']): Capabilities {
  const receivers = scheme === 'single' || scheme === 'ab' ? 1 : 2;
  return { stateContractVersion: 1, providerGeneration: 7, vfoScheme: scheme, receivers,
    capabilities: receivers === 2 ? ['dual_rx'] : [], modes: ['USB'] } as unknown as Capabilities;
}

function table(profile: string, name: string): string {
  return profile.split(/^\[/m).find((section) => section.startsWith(`${name}]\n`)) ?? '';
}

const profilesWithoutSlotReadback = readdirSync('../rigs').filter((file) => file.endsWith('.toml')).flatMap((file) => {
  const profile = readFileSync(`../rigs/${file}`, 'utf8');
  const vfo = table(profile, 'vfo');
  const scheme = /^scheme\s*=\s*"(ab|main_sub|ab_shared|single)"/m.exec(vfo)?.[1] as Capabilities['vfoScheme'];
  const readback = /^readback\s*=\s*"([^"]+)"/m.exec(vfo)?.[1] ?? 'none';
  const recall = /^recall\s*=\s*true\b/m.test(table(profile, 'memory'));
  // CI-V declares a byte array for implemented commands, and an inline
  // { absent = ... } table for commands the radio cannot perform.
  const hasMemory = recall || /^(?:set_memory_mode|memory_to_vfo|memory_write|memory_clear)\s*=\s*\[/m.test(table(profile, 'commands'));
  return hasMemory && readback !== 'absolute' ? [{ file, scheme, recall }] : [];
});

describe('MOR-1409 A05a memory command authority', () => {
  beforeEach(() => { h.calls.length = 0; h.throwOnCall = 0; h.state = state(); h.caps = caps('main_sub'); });
  afterEach(() => {
    resetCommandLifecycle();
    vi.useRealTimers();
  });

  it('uses strict observed state and starts ordered non-optimistic intents with distinct lifecycle ids', () => {
    // The fresh slot wins when the receiver-level reading is different.
    h.state!.main.freqHz = 7_100_000;
    h.state!.main.mode = 'LSB';
    const handlers = makeMemoryHandlers();
    expect(handlers.onRecall(1)).toBe(true);
    expect(handlers.onStore(2, 14_074_000, 'USB')).toBe(true);
    expect(handlers.onClear(99)).toBe(true);
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'set_memory_mode', params: { channel: 1 } }, { name: 'memory_to_vfo', params: { channel: 1 } },
      { name: 'set_memory_mode', params: { channel: 2 } }, { name: 'memory_write', params: {} },
      { name: 'memory_clear', params: { channel: 99 } },
    ]);
    expect(new Set(h.calls.map((call) => call.id)).size).toBe(h.calls.length);
    expect(h.calls.every((call) => call.extraArgs.length === 0)).toBe(true);
  });

  it('recalls a channel listed from the radio only when the profile can list memories (MOR-3627)', () => {
    const handlers = makeMemoryHandlers();
    expect(handlers.onRecallListed(0, 4)).toBe(false);
    h.caps = { ...caps('ab'), capabilities: ['memory_read'] } as Capabilities;
    for (const invalid of [[-1, 4], [0, -1], [0, NaN], [1.5, 4]] as const) {
      expect(handlers.onRecallListed(invalid[0], invalid[1])).toBe(false);
    }
    expect(h.calls).toHaveLength(0);
    expect(handlers.onRecallListed(0, 4)).toBe(true);
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'set_memory_mode', params: { channel: 4, group: 0 } },
    ]);
  });

  it('accepts real relative and unslotted topology identities without inventing A or B', () => {
    for (const scheme of ['ab', 'single', 'ab_shared'] as const) {
      h.state = state(scheme);
      h.caps = caps(scheme);
      if (scheme === 'ab') {
        h.caps = { ...h.caps, vfoReadback: 'selected_unselected' };
        delete (h.state.fieldStatus as Record<string, unknown>)['main.activeSlot'];
      }
      expect(makeMemoryHandlers().onRecall(3)).toBe(true);
    }
  });

  it('rejects all invalid channels and stale/default/unavailable authority before dispatch', () => {
    const handlers = makeMemoryHandlers();
    for (const invalid of [0, 100, NaN, Infinity, 1.5, Number.MAX_SAFE_INTEGER + 1]) {
      expect(handlers.onRecall(invalid)).toBe(false);
    }
    (h.state!.fieldStatus as Record<string, unknown>)['main.vfoA.freqHz'] = { ...fresh, freshness: 'stale' };
    expect(handlers.onStore(1, 14_074_000, 'USB')).toBe(false);
    h.state = state();
    (h.state.main.vfoA as { freqHz: number }).freqHz = 0;
    expect(handlers.onStore(1, 0, 'USB')).toBe(false);
    expect(h.calls).toHaveLength(0);
  });

  it('rejects each supplied store value that no longer equals the observed snapshot', () => {
    const handlers = makeMemoryHandlers();
    expect(handlers.onStore(1, 7_100_000, 'USB')).toBe(false);
    expect(handlers.onStore(1, 14_074_000, 'LSB')).toBe(false);
    expect(h.calls).toHaveLength(0);
  });

  it('requires a non-empty, observed, fresh, and available mode leaf before store dispatch', () => {
    const handlers = makeMemoryHandlers();
    (h.state!.main.vfoA as { mode: string }).mode = '';
    expect(handlers.onStore(1, 14_074_000, '')).toBe(false);

    for (const modeStatus of [
      undefined,
      { ...fresh, observed: false },
      { ...fresh, freshness: 'stale' },
      { ...fresh, availability: 'unavailable' },
    ]) {
      h.state = state();
      (h.state!.fieldStatus as Record<string, unknown>)['main.vfoA.mode'] = modeStatus;
      expect(handlers.onStore(1, 14_074_000, 'USB')).toBe(false);
    }
    expect(h.calls).toHaveLength(0);
  });

  it('routes recall/store/clear on a single-receiver radio although active is structurally unobservable (MOR-1423)', () => {
    h.caps = caps('ab');
    h.state = state('ab');
    delete (h.state.fieldStatus as Record<string, unknown>).active;

    const handlers = makeMemoryHandlers();
    expect(handlers.onRecall(1)).toBe(true);
    expect(handlers.onStore(2, 14_074_000, 'USB')).toBe(true);
    expect(handlers.onClear(99)).toBe(true);
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'set_memory_mode', params: { channel: 1 } }, { name: 'memory_to_vfo', params: { channel: 1 } },
      { name: 'set_memory_mode', params: { channel: 2 } }, { name: 'memory_write', params: {} },
      { name: 'memory_clear', params: { channel: 99 } },
    ]);
  });

  it.each([undefined, { ...fresh, freshness: 'stale' }])(
    'still requires fresh, observed active on dual-receiver radios (%j)', (status) => {
      (h.state!.fieldStatus as Record<string, unknown>).active = status;
      h.caps = { ...caps('main_sub'), capabilities: ['dual_rx', 'memory_read'] };

      const handlers = makeMemoryHandlers();
      expect(handlers.onRecall(1)).toBe(false);
      expect(handlers.onRecallListed(0, 1)).toBe(false);
      expect(handlers.onStore(1, 14_074_000, 'USB')).toBe(false);
      expect(handlers.onClear(1)).toBe(false);
      expect(h.calls).toHaveLength(0);
    },
  );

  it('rejects absent active identity, generation drift, and impossible physical topology before dispatch', () => {
    const handlers = makeMemoryHandlers();
    h.state = { ...h.state!, active: undefined } as unknown as ServerState;
    expect(handlers.onRecall(1)).toBe(false);
    h.state = state();
    h.caps = { ...caps('main_sub'), providerGeneration: 8 };
    expect(handlers.onRecall(1)).toBe(false);
    h.caps = { ...caps('main_sub'), capabilities: [] };
    h.state = { ...state(), active: 'SUB' };
    expect(handlers.onRecall(1)).toBe(false);
    expect(h.calls).toHaveLength(0);
  });

  it('covers slotted topologies whose profiles report no slot', () => {
    expect(profilesWithoutSlotReadback.some(({ scheme }) => scheme === 'main_sub')).toBe(true);
  });

  it.each(profilesWithoutSlotReadback)('dispatches Recall, Store and Clear with no observed slot ($file)', async ({ scheme, recall }) => {
    vi.useFakeTimers();
    h.caps = {
      ...caps(scheme),
      memory: { recall } as Capabilities['memory'],
    };
    h.state = state(scheme);
    const statuses = h.state.fieldStatus as Record<string, unknown>;
    delete statuses['main.activeSlot'];
    // The retained A value and its readings may differ from the receiver readout.
    h.state.main.freqHz = 7_100_000;
    h.state.main.mode = 'LSB';
    if (h.caps.receivers === 1) delete statuses.active;

    expect(makeMemoryHandlers().onRecall(1)).toBe(true);
    const target = { group: null, channel: 1 };
    const readSlot = async () => null;
    // Exercise dispatch authority for each verb. The window independently
    // offers only the verbs advertised by the profile.
    const write = requestRadioStore({ ...target, frequencyHz: 7_100_000, mode: 'LSB' }, readSlot);
    const clear = requestRadioClear(target, readSlot);
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'set_memory_mode', params: recall ? { channel: 1, recall: true } : { channel: 1 } },
      ...(recall ? [] : [{ name: 'memory_to_vfo', params: { channel: 1 } }]),
      { name: 'memory_write', params: { channel: 1 } },
      { name: 'memory_clear', params: { channel: 1 } },
    ]);
    for (const command of getCommandLifecycles().filter(({ name }) => name === 'memory_write' || name === 'memory_clear')) {
      acknowledgeCommand(command.id, command.originalEpoch, 7);
    }
    await vi.advanceTimersByTimeAsync(25);
    await expect(write).resolves.toMatchObject({ outcome: 'unread' });
    await expect(clear).resolves.toMatchObject({ outcome: 'unread' });
  });

  it('blocks only Store when the receiver reading without a slot is stale or unobserved', () => {
    const statuses = h.state!.fieldStatus as Record<string, unknown>;
    delete statuses['main.activeSlot'];
    statuses['main.freqHz'] = { ...fresh, freshness: 'stale' };
    const handlers = makeMemoryHandlers();
    expect(getMemoryActionState()).toEqual({ blockedReason: null, reading: null });
    expect(handlers.onStore(1, 14_074_000, 'USB')).toBe(false);
    statuses['main.freqHz'] = fresh;
    delete statuses['main.mode'];
    expect(handlers.onStore(1, 14_074_000, 'USB')).toBe(false);
    expect(handlers.onRecall(1)).toBe(true);
    expect(handlers.onClear(1)).toBe(true);
    expect(h.calls.map(({ name }) => name)).toEqual(['set_memory_mode', 'memory_to_vfo', 'memory_clear']);
  });

  it('propagates member exceptions without false success or a rollback transaction', () => {
    h.throwOnCall = 1;
    expect(() => makeMemoryHandlers().onRecall(1)).toThrow('injected dispatcher failure');
    expect(h.calls).toHaveLength(0);

    h.throwOnCall = 2;
    expect(() => makeMemoryHandlers().onRecall(1)).toThrow('injected dispatcher failure');
    expect(h.calls.map((call) => call.name)).toEqual(['set_memory_mode']);
  });

  it('keeps memory ownership out of raw transport, optimistic state, and Store writers', () => {
    const source = readFileSync('src/lib/runtime/commands/panel-commands.ts', 'utf8');
    const memory = source.slice(source.indexOf('/* ── Memory Handlers'));
    expect(memory).not.toMatch(/\b(?:sendCommand|patchRadioState|patchReceiver|patchActiveReceiver|optimistic)\b/);
  });

  describe('the V/M switch (MOR-5872)', () => {
    const TAG = 'select_tuning_source';
    const frames = () => h.calls.map(({ name, params }) => ({ name, params }));

    beforeEach(() => resetTuningSourceToggleForTests());

    it('reverses the pending target on a second distinct press before readback', () => {
      h.caps = { ...caps('main_sub'), capabilities: [TAG] };
      h.state = { ...state(), tuningSource: 'vfo' };
      expect(makeMemoryHandlers().onToggleTuningSource()).toBe(true);
      expect(makeMemoryHandlers().onToggleTuningSource()).toBe(true);
      expect(frames()).toEqual([
        { name: 'set_memory_mode', params: { source: 'memory' } },
        { name: 'set_memory_mode', params: { source: 'vfo' } },
      ]);
    });

    it('asks for memory again after the radio refused the first switch', () => {
      h.caps = { ...caps('main_sub'), capabilities: [TAG] };
      h.state = { ...state(), tuningSource: 'vfo' };
      const handlers = makeMemoryHandlers();
      expect(handlers.onToggleTuningSource()).toBe(true);
      const first = getCommandLifecycles()[0];
      failCommand(first.id, first.originalEpoch, 7, 'refused');
      expect(handlers.onToggleTuningSource()).toBe(true);
      expect(frames()).toEqual([
        { name: 'set_memory_mode', params: { source: 'memory' } },
        { name: 'set_memory_mode', params: { source: 'memory' } },
      ]);
    });

    it('uses the readback again after the pending target expires', () => {
      vi.useFakeTimers();
      h.caps = { ...caps('main_sub'), capabilities: [TAG] };
      h.state = { ...state(), tuningSource: 'vfo' };
      const handlers = makeMemoryHandlers();
      expect(handlers.onToggleTuningSource()).toBe(true);
      vi.advanceTimersByTime(2_500);
      expect(handlers.onToggleTuningSource()).toBe(true);
      expect(frames()).toEqual([
        { name: 'set_memory_mode', params: { source: 'memory' } },
        { name: 'set_memory_mode', params: { source: 'memory' } },
      ]);
    });

    it('sends the source, and nothing else, only for a radio that publishes the tag', () => {
      const handlers = makeMemoryHandlers();
      expect(handlers.onSelectTuningSource('vfo')).toBe(false);
      expect(handlers.onReturnToVfo()).toBe(false);
      expect(memoryTagLeave()).toBeNull();
      expect(h.calls).toHaveLength(0);

      h.caps = { ...caps('main_sub'), capabilities: ['dual_rx', TAG] } as Capabilities;
      expect(handlers.onSelectTuningSource('memory')).toBe(true);
      expect(handlers.onReturnToVfo()).toBe(true);
      expect(frames()).toEqual([
        { name: 'set_memory_mode', params: { source: 'memory' } },
        { name: 'set_memory_mode', params: { source: 'vfo' } },
      ]);
      expect(new Set(h.calls.map((call) => call.id)).size).toBe(2);
      expect(h.calls.every((call) => call.extraArgs.length === 0)).toBe(true);
    });

    it('hands the memory tag the localized name of the action and the action itself', () => {
      expect(memoryTagLeave()).toBeNull();
      h.caps = { ...caps('main_sub'), capabilities: [TAG] } as Capabilities;
      const leave = memoryTagLeave();
      expect(leave).not.toBeNull();
      expect(leave!.label).toBe('core.memory.returnToVfo');
      h.calls.length = 0;
      leave!.run();
      expect(frames()).toEqual([{ name: 'set_memory_mode', params: { source: 'vfo' } }]);
    });

    it("toggles to the source opposite the one the radio reports, and sends nothing while it reports none", () => {
      h.caps = { ...caps('main_sub'), capabilities: [TAG] } as Capabilities;
      const handlers = makeMemoryHandlers();
      // A CI-V radio never reports its mode; a value this client does not
      // know has no known opposite.
      for (const unknown of [undefined, null, 'satellite']) {
        h.state = { ...state(), tuningSource: unknown } as unknown as ServerState;
        expect(handlers.onToggleTuningSource()).toBe(false);
      }
      expect(h.calls).toHaveLength(0);

      h.state = { ...state(), tuningSource: 'memory' } as ServerState;
      expect(dispatchKeyboardRadioAction({ action: 'toggle_tuning_source' })).toBe(true);
      h.state = { ...state(), tuningSource: 'vfo' } as ServerState;
      expect(handlers.onToggleTuningSource()).toBe(true);
      expect(frames()).toEqual([
        { name: 'set_memory_mode', params: { source: 'vfo' } },
        { name: 'set_memory_mode', params: { source: 'memory' } },
      ]);
    });
  });
});

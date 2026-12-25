import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import { h } from '../../adapters/__tests__/conformance/harness';
import {
  getLocalTuneBlockedReason, getMemoryActionState, makeMemoryHandlers, makeVfoHandlers,
  requestRadioClear, requestRadioStore,
} from '../panel-commands';
import { resetSharedTuningAccumulatorForTests } from '../tuning-accumulator';
import { acknowledgeCommand, getCommandLifecycles, resetCommandLifecycle } from '$lib/stores/commands.svelte';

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

beforeEach(() => { h.sendCommand.mockClear(); });
afterEach(() => {
  resetCommandLifecycle();
  vi.useRealTimers();
});

it('covers slotted topologies whose profiles report no slot', () => {
  expect(profilesWithoutSlotReadback.some(({ scheme }) => scheme === 'main_sub')).toBe(true);
});

it.each(profilesWithoutSlotReadback)('dispatches Recall, Store and Clear with no observed slot ($file)', async ({ scheme, recall }) => {
  vi.useFakeTimers();
  const receivers = scheme === 'ab' || scheme === 'single' ? 1 : 2;
  const providerGeneration = 7;
  h.caps = {
    stateContractVersion: 1, providerGeneration, vfoScheme: scheme, receivers,
    capabilities: receivers === 2 ? ['dual_rx'] : [], modes: ['USB'],
    memory: { recall } as Capabilities['memory'],
  } as unknown as Capabilities;
  const fresh = { storePath: 'x', observed: true, freshness: 'fresh', availability: 'available' } as const;
  // The retained A value and its readings may differ from the receiver readout.
  h.state = {
    stateContractVersion: 1, providerGeneration, active: 'MAIN',
    main: {
      freqHz: 7_100_000, mode: 'LSB',
      activeSlot: 'A', vfoA: { freqHz: 14_074_000, mode: 'USB' },
    },
    fieldStatus: {
      ...(receivers === 2 ? { active: fresh } : {}),
      'main.freqHz': fresh, 'main.mode': fresh,
      'main.vfoA.freqHz': fresh, 'main.vfoA.mode': fresh,
    },
  } as unknown as ServerState;

  expect(makeMemoryHandlers().onRecall(1)).toBe(true);
  const target = { group: null, channel: 1 };
  const readSlot = async () => null;
  // Exercise dispatch authority for each verb. The window independently
  // offers only the verbs advertised by the profile.
  const write = requestRadioStore({ ...target, frequencyHz: 7_100_000, mode: 'LSB' }, readSlot);
  const clear = requestRadioClear(target, readSlot);
  expect(h.sendCommand.mock.calls.map(([name, params]) => ({ name, params }))).toEqual([
    { name: 'set_memory_mode', params: recall ? { channel: 1, recall: true } : { channel: 1 } },
    ...(recall ? [] : [{ name: 'memory_to_vfo', params: { channel: 1 } }]),
    { name: 'memory_write', params: { channel: 1 } },
    { name: 'memory_clear', params: { channel: 1 } },
  ]);
  for (const command of getCommandLifecycles().filter(({ name }) => name === 'memory_write' || name === 'memory_clear')) {
    acknowledgeCommand(command.id, command.originalEpoch, providerGeneration);
  }
  await vi.advanceTimersByTimeAsync(25);
  await expect(write).resolves.toMatchObject({ outcome: 'unread' });
  await expect(clear).resolves.toMatchObject({ outcome: 'unread' });
});

const dualReceiverProfiles = readdirSync('../rigs').filter((file) => file.endsWith('.toml')
  && /^scheme\s*=\s*"main_sub"/m.test(table(readFileSync(`../rigs/${file}`, 'utf8'), 'vfo')));

/** A dual receiver as it reports itself: both receiver readouts, no A/B slot. */
function dualReceiver(active: 'MAIN' | 'SUB', unread: readonly string[] = []): void {
  const fresh = { storePath: 'x', observed: true, freshness: 'fresh', availability: 'available' } as const;
  h.caps = {
    stateContractVersion: 1, providerGeneration: 7, vfoScheme: 'main_sub', receivers: 2,
    capabilities: ['dual_rx'], modes: ['USB', 'CW'],
  } as unknown as Capabilities;
  h.state = {
    stateContractVersion: 1, providerGeneration: 7, active,
    // `activeSlot` is the server's default, not a reading.
    main: { freqHz: 14_074_000, mode: 'USB', activeSlot: 'A', vfoA: { freqHz: 0, mode: '' } },
    sub: { freqHz: 7_030_000, mode: 'CW', activeSlot: 'A', vfoA: { freqHz: 0, mode: '' } },
    fieldStatus: Object.fromEntries(
      ['active', 'main.freqHz', 'main.mode', 'sub.freqHz', 'sub.mode']
        .map((path) => [path, unread.includes(path)
          ? { ...fresh, observed: false, freshness: 'unknown', availability: 'missing' } : fresh]),
    ),
  } as unknown as ServerState;
}

const sentFrames = () => h.sendCommand.mock.calls.map(([name, params]) => ({ name, params }));

describe('MOR-6388 dual receivers that report no A/B slot', () => {
  beforeEach(() => resetSharedTuningAccumulatorForTests());

  it('finds dual-receiver profiles', () => {
    expect(dualReceiverProfiles.length).toBeGreaterThan(1);
  });

  it.each([
    ['MAIN', { frequencyHz: 14_074_000, mode: 'USB' }],
    ['SUB', { frequencyHz: 7_030_000, mode: 'CW' }],
  ] as const)('stores the readout of the active %s receiver; Recall and Clear send too', async (active, reading) => {
    vi.useFakeTimers();
    dualReceiver(active);
    expect(getMemoryActionState()).toEqual({ blockedReason: null, reading });
    expect(makeMemoryHandlers().onRecall(5)).toBe(true);
    const write = requestRadioStore({ group: 2, channel: 5, ...reading }, async () => null);
    const clear = requestRadioClear({ group: 2, channel: 5 }, async () => null);
    expect(sentFrames().slice(-2)).toEqual([
      { name: 'memory_write', params: { channel: 5, group: 2 } },
      { name: 'memory_clear', params: { channel: 5, group: 2 } },
    ]);
    for (const command of getCommandLifecycles()) acknowledgeCommand(command.id, command.originalEpoch, 7);
    await vi.advanceTimersByTimeAsync(25);
    await Promise.all([write, clear]);
  });

  it.each([
    ['MAIN', [], null],
    ['SUB', [], null],
    [null, ['active'], 'core.memory.window.receiverUnknown'],
    ['SUB', ['sub.freqHz'], 'core.memory.window.storeReadingUnknown'],
    ['SUB', ['sub.mode'], 'core.memory.window.storeReadingUnknown'],
  ] as const)('a RigPlane-list tune of %s with %j unread: blocked reason %s matches what is sent', (receiver, unread, reason) => {
    dualReceiver(receiver ?? 'MAIN', unread);
    expect(getLocalTuneBlockedReason(receiver)).toBe(reason);
    if (receiver === null) return;
    const index = receiver === 'SUB' ? 1 : 0;
    const vfo = makeVfoHandlers();
    vfo.onFreqChange(10_120_000, index, 'jump');
    vfo.onModeChange('CW', index);
    expect(sentFrames().length === 2).toBe(reason === null);
  });
});

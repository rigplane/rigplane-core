import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import { h } from '../../adapters/__tests__/conformance/harness';
import { makeMemoryHandlers, requestRadioClear, requestRadioStore } from '../panel-commands';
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

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Capabilities } from '$lib/types/capabilities';
import type { MemoryEntryDto } from '$lib/types/memory-list';
import type { ServerState } from '$lib/types/state';
import type { CommandDeliveryEvent } from '$lib/transport/ws-client';

const h = vi.hoisted(() => ({
  state: null as ServerState | null,
  caps: null as Capabilities | null,
  delivery: undefined as ((event: CommandDeliveryEvent) => void) | undefined,
  calls: [] as Array<{ name: string; params: Record<string, unknown>; id: string }>,
}));

vi.mock('$lib/stores/radio.svelte', () => ({
  getRadioState: () => h.state,
  getActiveReceiver: () => h.state?.active === 'SUB' ? h.state?.sub : h.state?.main,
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
  onCommandDelivery: (handler: (event: CommandDeliveryEvent) => void) => {
    h.delivery = handler;
    return () => undefined;
  },
  onControlSessionTransition: () => () => undefined,
  sendCommand: (name: string, params: Record<string, unknown>, id: string) => {
    h.calls.push({ name, params, id });
    return true;
  },
}));
vi.mock('$lib/runtime/frontend-runtime', () => ({
  runtime: { controlSession: { state: 'connected', epoch: 7 } },
}));
vi.mock('$lib/audio/audio-manager', () => ({ audioManager: {} }));
vi.mock('$lib/stores/tuning.svelte', () => ({ getTuningStep: () => 1_000 }));
vi.mock('$lib/i18n', () => ({ t: (key: string) => key }));

import {
  requestRadioClear,
  requestRadioStore,
} from '../panel-commands';
import {
  acknowledgeCommand,
  failCommand,
  getCommandLifecycles,
  resetCommandLifecycle,
} from '$lib/stores/commands.svelte';

const FREQ = 14_074_000;
const MODE = 'USB';

const fresh = { storePath: 'x', observed: true, freshness: 'fresh', availability: 'available' } as const;

function state(): ServerState {
  const receiver = { freqHz: FREQ, mode: MODE, activeSlot: 'A', vfoA: { freqHz: FREQ, mode: MODE } };
  const fieldStatus: Record<string, typeof fresh> = {
    active: fresh, 'main.activeSlot': fresh, 'main.vfoA.freqHz': fresh, 'main.vfoA.mode': fresh,
    'main.freqHz': fresh, 'main.mode': fresh, 'sub.activeSlot': fresh, 'sub.vfoA.freqHz': fresh, 'sub.vfoA.mode': fresh,
    'sub.freqHz': fresh, 'sub.mode': fresh,
  };
  return { stateContractVersion: 1, providerGeneration: 7, active: 'MAIN', main: receiver, sub: receiver, fieldStatus } as unknown as ServerState;
}

function caps(): Capabilities {
  return { stateContractVersion: 1, providerGeneration: 7, vfoScheme: 'main_sub', receivers: 2, capabilities: [], modes: ['USB'] } as unknown as Capabilities;
}

function stored(group: number, channel: number, frequencyHz: number = FREQ, mode: string = MODE): MemoryEntryDto {
  return { group, channel, empty: false, status: 'stored', name: 'Pine Ridge', frequencyHz, mode };
}

function ackPending(index: number): void {
  const lifecycle = getCommandLifecycles()[index];
  expect(lifecycle).toBeDefined();
  acknowledgeCommand(lifecycle.id, lifecycle.originalEpoch, 7);
}

function failPending(index: number, message: string): void {
  const lifecycle = getCommandLifecycles()[index];
  expect(lifecycle).toBeDefined();
  failCommand(lifecycle.id, lifecycle.originalEpoch, 7, message);
}

describe('MOR-6205 requestRadioStore', () => {
  beforeEach(() => { h.calls.length = 0; h.state = state(); h.caps = caps(); });
  afterEach(() => resetCommandLifecycle());

  it('refuses a stale VFO without sending anything', async () => {
    const result = await requestRadioStore(
      { group: 0, channel: 5, frequencyHz: FREQ, mode: 'LSB' },
      async () => stored(0, 5),
    );
    expect(result).toMatchObject({ outcome: 'refused', message: 'core.memory.window.writeStale' });
    expect(h.calls).toHaveLength(0);
  });

  it('sends ONE grouped write with no select (readable radio)', async () => {
    const promise = requestRadioStore({ group: 0, channel: 5, frequencyHz: FREQ, mode: MODE }, async () => stored(0, 5));
    await Promise.resolve();
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'memory_write', params: { channel: 5, group: 0 } },
    ]);
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'stored', group: 0, channel: 5 });
    // Still one frame after the ack: no select ever follows the write.
    expect(h.calls.map(({ name }) => name)).toEqual(['memory_write']);
  });

  it('reads back a channel-listed slot after the one write and reports the store', async () => {
    const readSlot = vi.fn(async () => stored(0, 5));
    const promise = requestRadioStore({ group: null, channel: 5, frequencyHz: FREQ, mode: MODE }, readSlot);
    await Promise.resolve();
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'memory_write', params: { channel: 5 } },
    ]);
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'stored', group: null, channel: 5 });
    expect(readSlot).toHaveBeenCalledExactlyOnceWith(null, 5);
  });

  it('reports a mismatch read back on a channel-listed slot', async () => {
    const promise = requestRadioStore(
      { group: null, channel: 5, frequencyHz: FREQ, mode: MODE },
      async () => stored(0, 5, 7_100_000, 'LSB'),
    );
    await Promise.resolve();
    ackPending(0);
    const result = await promise;
    expect(result.outcome).toBe('mismatch');
    expect(result.entry).toMatchObject({ frequencyHz: 7_100_000, mode: 'LSB' });
  });

  it('reports an empty read-back on a channel-listed slot as not stored', async () => {
    const empty: MemoryEntryDto = { group: 0, channel: 5, empty: true, status: 'empty' };
    const promise = requestRadioStore({ group: null, channel: 5, frequencyHz: FREQ, mode: MODE }, async () => empty);
    await Promise.resolve();
    ackPending(0);
    const result = await promise;
    expect(result.outcome).toBe('not-stored');
    expect(result.entry).toEqual(empty);
  });

  it('says only what was sent when the server has no memory listing (404)', async () => {
    const readSlot = vi.fn(async (): Promise<MemoryEntryDto | null> => {
      throw new Error('fetchMemoryPage: 404');
    });
    const promise = requestRadioStore({ group: null, channel: 5, frequencyHz: FREQ, mode: MODE }, readSlot);
    await Promise.resolve();
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'sent', entry: null });
    // The verdict is sent AFTER the single read answered 404 — not instead of it.
    expect(readSlot).toHaveBeenCalledExactlyOnceWith(null, 5);
  });

  it('reports a non-404 read failure as unread, not sent', async () => {
    const readSlot = vi.fn(async (): Promise<MemoryEntryDto | null> => {
      throw new Error('fetchMemoryPage: 503');
    });
    const promise = requestRadioStore({ group: null, channel: 5, frequencyHz: FREQ, mode: MODE }, readSlot);
    await Promise.resolve();
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'unread' });
  });

  it('reports a refused grouped write and sends nothing else', async () => {
    const promise = requestRadioStore({ group: 0, channel: 5, frequencyHz: FREQ, mode: MODE }, async () => stored(0, 5));
    await Promise.resolve();
    failPending(0, 'the radio refused the write');
    await expect(promise).resolves.toMatchObject({ outcome: 'refused', message: 'the radio refused the write' });
    expect(h.calls.map(({ name }) => name)).toEqual(['memory_write']);
  });

  it('reports a refused channel-listed write and sends nothing else', async () => {
    const promise = requestRadioStore({ group: null, channel: 5, frequencyHz: FREQ, mode: MODE }, async () => stored(0, 5));
    await Promise.resolve();
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'memory_write', params: { channel: 5 } },
    ]);
    failPending(0, 'the radio refused the write');
    await expect(promise).resolves.toMatchObject({ outcome: 'refused', message: 'the radio refused the write' });
    expect(h.calls.map(({ name }) => name)).toEqual(['memory_write']);
  });

  it('reports a refused write and never reads back', async () => {
    const readSlot = vi.fn(async () => stored(0, 5));
    const promise = requestRadioStore({ group: 0, channel: 6, frequencyHz: FREQ, mode: MODE }, readSlot);
    await Promise.resolve();
    failPending(0, 'the radio refused the write');
    await expect(promise).resolves.toMatchObject({ outcome: 'refused', message: 'the radio refused the write' });
    expect(readSlot).not.toHaveBeenCalled();
  });

  it('reports an empty slot as not stored', async () => {
    const empty: MemoryEntryDto = { group: 0, channel: 6, empty: true, status: 'empty' };
    const promise = requestRadioStore({ group: 0, channel: 6, frequencyHz: FREQ, mode: MODE }, async () => empty);
    await Promise.resolve();
    ackPending(0);
    const result = await promise;
    expect(result.outcome).toBe('not-stored');
    expect(result.entry).toEqual(empty);
  });

  it('reports another frequency or mode as a mismatch', async () => {
    const promise = requestRadioStore(
      { group: 0, channel: 5, frequencyHz: FREQ, mode: MODE },
      async () => stored(0, 5, 7_100_000, 'LSB'),
    );
    await Promise.resolve();
    ackPending(0);
    const result = await promise;
    expect(result.outcome).toBe('mismatch');
    expect(result.entry).toMatchObject({ frequencyHz: 7_100_000, mode: 'LSB' });
  });

  it.each([
    ['an unreadable record', { group: 0, channel: 7, empty: false, status: 'unreadable' } as MemoryEntryDto],
    ['a failed read', null],
  ])('reports %s as unread', async (_label, entry) => {
    const promise = requestRadioStore(
      { group: 0, channel: 7, frequencyHz: FREQ, mode: MODE },
      entry === null ? async () => { throw new Error('no route'); } : async () => entry,
    );
    await Promise.resolve();
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'unread' });
  });

  it('reads an older server entry without a status', async () => {
    const legacy: MemoryEntryDto = { group: 0, channel: 5, empty: false, frequencyHz: FREQ, mode: MODE };
    const promise = requestRadioStore({ group: 0, channel: 5, frequencyHz: FREQ, mode: MODE }, async () => legacy);
    await Promise.resolve();
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'stored' });
  });
});

describe('MOR-6205 requestRadioClear', () => {
  beforeEach(() => { h.calls.length = 0; h.state = state(); h.caps = caps(); });
  afterEach(() => resetCommandLifecycle());

  it('clears the chosen group and channel, then reports the emptied slot', async () => {
    const empty: MemoryEntryDto = { group: 0, channel: 5, empty: true, status: 'empty' };
    const promise = requestRadioClear({ group: 0, channel: 5 }, async () => empty);
    await Promise.resolve();
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'memory_clear', params: { channel: 5, group: 0 } },
    ]);
    ackPending(0);
    const result = await promise;
    expect(result.outcome).toBe('cleared');
    expect(result.entry).toEqual(empty);
  });

  it('reports a channel the radio kept as still stored', async () => {
    const promise = requestRadioClear({ group: 0, channel: 5 }, async () => stored(0, 5));
    await Promise.resolve();
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'still-stored' });
  });

  it('reads back a channel-listed slot after the bare clear and reports it cleared', async () => {
    const readSlot = vi.fn(async (): Promise<MemoryEntryDto | null> => ({
      group: 0, channel: 5, empty: true, status: 'empty',
    }));
    const promise = requestRadioClear({ group: null, channel: 5 }, readSlot);
    await Promise.resolve();
    expect(h.calls.map(({ name, params }) => ({ name, params }))).toEqual([
      { name: 'memory_clear', params: { channel: 5 } },
    ]);
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'cleared' });
    expect(readSlot).toHaveBeenCalledExactlyOnceWith(null, 5);
  });

  it('reports a still-stored channel-listed slot after the bare clear', async () => {
    const promise = requestRadioClear({ group: null, channel: 5 }, async () => stored(0, 5));
    await Promise.resolve();
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'still-stored' });
  });

  it('says only what was sent when the server has no memory listing (404)', async () => {
    const readSlot = vi.fn(async (): Promise<MemoryEntryDto | null> => {
      throw new Error('fetchMemoryPage: 404');
    });
    const promise = requestRadioClear({ group: null, channel: 5 }, readSlot);
    await Promise.resolve();
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'sent', entry: null });
    // The verdict is sent AFTER the single read answered 404 — not instead of it.
    expect(readSlot).toHaveBeenCalledExactlyOnceWith(null, 5);
  });

  it('reports a non-404 read failure after the clear as unread, not sent', async () => {
    const readSlot = vi.fn(async (): Promise<MemoryEntryDto | null> => {
      throw new Error('fetchMemoryPage: 500');
    });
    const promise = requestRadioClear({ group: null, channel: 5 }, readSlot);
    await Promise.resolve();
    ackPending(0);
    await expect(promise).resolves.toMatchObject({ outcome: 'unread' });
  });

  it('reports a refused clear with the server message', async () => {
    const promise = requestRadioClear({ group: 0, channel: 5 }, async () => null);
    await Promise.resolve();
    failPending(0, 'a group/band is required to address a memory channel on this radio');
    await expect(promise).resolves.toMatchObject({
      outcome: 'refused',
      message: 'a group/band is required to address a memory channel on this radio',
    });
  });
});

describe.each([
  ['memory_write', requestRadioStore],
  ['memory_clear', requestRadioClear],
] as const)('MOR-4853 %s without an acknowledgement', (name, requestMutation) => {
  beforeEach(() => {
    vi.useFakeTimers();
    h.calls.length = 0;
    h.state = state();
    h.caps = caps();
  });
  afterEach(() => {
    resetCommandLifecycle();
    vi.useRealTimers();
  });

  it.each([
    ['client deadline', 'matching'],
    ['command_timeout', 'matching'],
    ['command_timeout', 'different'],
    ['command_timeout', 'missing'],
    ['command_timeout', 'unreadable'],
    ['command_timeout', '404'],
    ['command_timeout', '500'],
  ] as const)(
    'reports unknown for %s, then reads %s once', async (reason, readback) => {
      const success = name === 'memory_write' ? 'stored' : 'cleared';
      const empty: MemoryEntryDto = { group: 0, channel: 5, empty: true, status: 'empty' };
      const matching = name === 'memory_write' ? stored(0, 5) : empty;
      const different = name === 'memory_write' ? stored(0, 5, FREQ + 1_000) : stored(0, 5);
      const readSlot = vi.fn(async (): Promise<MemoryEntryDto | null> => {
        if (readback === '404' || readback === '500') throw new Error(`fetchMemoryPage: ${readback}`);
        if (readback === 'missing') return null;
        if (readback === 'unreadable') return { ...matching, status: 'unreadable' };
        return readback === 'matching' ? matching : different;
      });
      const result = requestMutation({
        group: null, channel: 5, frequencyHz: FREQ, mode: MODE, previousEntry: empty,
      }, readSlot);
      if (reason === 'client deadline') {
        await vi.advanceTimersByTimeAsync(5_025);
      } else {
        h.delivery!({
          commandId: h.calls[0].id, kind: 'response-error', originalEpoch: 7, eventEpoch: 7,
          errorCode: reason,
          error: 'Timed out waiting for the radio',
        });
        await vi.advanceTimersByTimeAsync(25);
      }
      const unknown = await result;
      expect(unknown).toMatchObject({ outcome: 'timed-out', entry: null });
      await vi.advanceTimersByTimeAsync(5_900);
      expect(readSlot).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(100);
      expect(readSlot).toHaveBeenCalledExactlyOnceWith(null, 5);
      const confirmed = await unknown.confirmation;
      if (readback === 'matching') expect(confirmed).toMatchObject({ outcome: success, entry: matching });
      else expect(confirmed).toBeNull();
      expect(h.calls.map((call) => call.name)).toEqual([name]);
    },
  );

  if (name === 'memory_write') {
    it.each([
      ['identical operating settings', {}, 'timed-out'],
      ['name only', { name: 'Renamed' }, 'timed-out'],
      ['no previous read', null, 'timed-out'],
      ['unobserved previous tone', { toneCentiHz: undefined }, 'timed-out'],
      ['changed tone', { toneCentiHz: 8_850 }, 'stored'],
      ['changed filter', { filter: 2 }, 'stored'],
      ['changed data mode', { dataMode: true }, 'stored'],
    ] as const)('uses stored settings as timeout evidence for %s', async (_case, previous, outcome) => {
      const current = { ...stored(0, 5), toneCentiHz: 10_000, filter: 1, dataMode: false };
      const pending = requestRadioStore({
        group: 0, channel: 5, frequencyHz: FREQ, mode: MODE,
        ...(previous !== null && { previousEntry: { ...current, ...previous } }),
      }, async () => current);
      h.delivery!({
        commandId: h.calls[0].id, kind: 'response-error', originalEpoch: 7, eventEpoch: 7,
        errorCode: 'command_timeout', error: 'Timed out waiting for the radio',
      });
      await vi.advanceTimersByTimeAsync(25);
      const result = await pending;
      await vi.advanceTimersByTimeAsync(6_000);
      await expect(result.confirmation).resolves.toMatchObject({ outcome, entry: current });
    });
  }

  it.each(['radio_nak', 'memory_store_refused_restored', 'memory_store_refused', 'memory_store_refused_left_on_target'])(
    'preserves %s without a read-back', async (errorCode) => {
      const readSlot = vi.fn(async () => stored(0, 5));
      const result = requestMutation({ group: null, channel: 5, frequencyHz: FREQ, mode: MODE }, readSlot);
      h.delivery!({
        commandId: h.calls[0].id, kind: 'response-error', originalEpoch: 7, eventEpoch: 7,
        errorCode, error: 'The radio rejected the command',
      });
      await vi.advanceTimersByTimeAsync(6_025);
      await expect(result).resolves.toMatchObject({
        outcome: 'refused', message: 'The radio rejected the command', errorCode, entry: null,
      });
      expect(readSlot).not.toHaveBeenCalled();
    },
  );
});

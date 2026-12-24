import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { MemoryChangeDto, MemoryChangeRequest } from '$lib/types/memory-change';

const wire = vi.hoisted(() => ({
  message: null as ((message: Record<string, unknown>) => void) | null,
  transition: null as ((transition: { state: string; epoch: number }) => void) | null,
  sent: [] as Array<{ name: string; params: Record<string, unknown>; id: string }>,
  accept: true,
}));

vi.mock('$lib/transport/ws-client', () => ({
  onMessage: (handler: typeof wire.message) => { wire.message = handler; return () => { wire.message = null; }; },
  onControlSessionTransition: (handler: typeof wire.transition) => {
    wire.transition = handler;
    return () => { wire.transition = null; };
  },
  sendCommand: (name: string, params: Record<string, unknown>, id: string) => {
    wire.sent.push({ name, params, id });
    return wire.accept;
  },
}));

import { sendMemoryChange } from '../memory-change';

const REQUEST: MemoryChangeRequest = { group: 0, channel: 7, expected: 'rev', action: 'clear' };
const DONE: MemoryChangeDto = {
  outcome: 'done', reason: null, detail: null, entry: null, revision: 'empty', keptRevision: 'rev',
};

beforeEach(() => {
  vi.useFakeTimers();
  wire.sent = [];
  wire.accept = true;
});
afterEach(() => vi.useRealTimers());

describe('sendMemoryChange', () => {
  it('resolves with the answer to its own command', async () => {
    const pending = sendMemoryChange(REQUEST);
    expect(wire.sent[0]).toMatchObject({ name: 'memory_change', params: REQUEST });
    wire.message?.({ type: 'response', id: 'someone else', ok: true, result: { ...DONE, outcome: 'refused' } });
    wire.message?.({ type: 'response', id: wire.sent[0].id, ok: true, result: DONE });
    expect(await pending).toEqual(DONE);
    expect(wire.message).toBeNull();
  });

  it('a command that never left changed nothing', async () => {
    wire.accept = false;
    expect(await sendMemoryChange(REQUEST)).toMatchObject({ outcome: 'not_sent', reason: 'no_connection' });
  });

  it('a refused command changed nothing', async () => {
    const pending = sendMemoryChange(REQUEST);
    wire.message?.({ type: 'response', id: wire.sent[0].id, ok: false, error: 'command_failed', message: 'no' });
    expect(await pending).toMatchObject({ outcome: 'not_sent', detail: 'no' });
  });

  it('silence, a lost connection and an unknown outcome are never a success', async () => {
    const silent = sendMemoryChange(REQUEST);
    vi.advanceTimersByTime(20_000);
    expect((await silent).outcome).toBe('uncertain');

    const lost = sendMemoryChange(REQUEST);
    wire.transition?.({ state: 'reconnecting', epoch: 2 });
    expect((await lost).outcome).toBe('uncertain');

    const unknown = sendMemoryChange(REQUEST);
    wire.message?.({ type: 'response', id: wire.sent[2].id, ok: true, result: { ...DONE, outcome: 'queued' } });
    expect((await unknown).outcome).toBe('uncertain');
  });
});

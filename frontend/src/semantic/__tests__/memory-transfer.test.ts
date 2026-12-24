import { describe, expect, it, vi } from 'vitest';
import type { MemoryChangeDto, MemoryChangeRequest } from '../../lib/types/memory-change';
import { planClear, planTransfer, type KnownSlot, type PlanSource } from '../memory-address-plan';
import { runTransfer, summarize, type TransferKind } from '../memory-transfer-run';
import { rowFromEntry } from '../memory-window-model';

function source(channel: number): PlanSource {
  const row = rowFromEntry({
    group: 0, channel, empty: false, status: 'stored', name: `CH${channel}`, frequencyHz: 145_000_000 + channel,
    mode: 'FM',
  }, true);
  if (row === null) throw new Error('a stored entry has a row');
  return { group: 0, channel, revision: `rev${channel}`, row };
}

const slot = (group: number, channel: number, revision: string | null = 'empty'): KnownSlot =>
  ({ group, channel, revision });

const answer = (patch: Partial<MemoryChangeDto> = {}): MemoryChangeDto => ({
  outcome: 'done', reason: null, detail: null, entry: null, revision: null, keptRevision: null, ...patch,
});

/** An in-memory radio: refuses what does not match, like the server does. */
function fakeRadio(slots: Record<string, string>) {
  const sent: MemoryChangeRequest[] = [];
  const send = vi.fn(async (request: MemoryChangeRequest): Promise<MemoryChangeDto> => {
    sent.push(request);
    const key = `${request.group}/${request.channel}`;
    if ((slots[key] ?? 'empty') !== request.expected) return answer({ outcome: 'changed', reason: 'slot_changed' });
    if (request.action === 'copy') slots[key] = request.source.revision;
    if (request.action === 'clear') delete slots[key];
    return answer();
  });
  return { slots, sent, send };
}

const run = (kind: TransferKind, steps: ReturnType<typeof planClear>, send: ReturnType<typeof fakeRadio>['send'], stopped = () => false) =>
  runTransfer(kind, steps, send, { onReport: () => {}, onChanged: () => {}, stopped });

describe('the address plan', () => {
  const slots = [slot(1, 0), slot(1, 1, 'rev'), slot(1, 2, null), slot(1, 3), slot(1, 4), slot(2, 0)];

  it('uses only numbers the radio reported empty, in order, with the gaps', () => {
    const plan = planTransfer([source(1), source(2), source(3)], slots, 1, 0);
    expect(plan.ok && plan.steps.map((step) => step.target)).toEqual([
      { group: 1, channel: 0 }, { group: 1, channel: 3 }, { group: 1, channel: 4 },
    ]);
  });

  it('starts from the chosen number and says when there is no room', () => {
    expect(planTransfer([source(1), source(2), source(3)], slots, 1, 1)).toEqual({ ok: false, free: 2, needed: 3 });
  });
});

describe('the transfer run', () => {
  const plan = () => {
    const result = planTransfer([source(1), source(2), source(3)], [slot(1, 0), slot(1, 1), slot(1, 2)], 1, 0);
    if (!result.ok) throw new Error('the plan has room');
    return result.steps;
  };
  const filled = () => ({ '0/1': 'rev1', '0/2': 'rev2', '0/3': 'rev3' });

  it('move clears a source only after its own copy came back done', async () => {
    const radio = fakeRadio(filled());
    const reports = await run('move', plan(), radio.send);
    expect(radio.sent.map((request) => `${request.action} ${request.group}/${request.channel}`)).toEqual([
      'copy 1/0', 'clear 0/1', 'copy 1/1', 'clear 0/2', 'copy 1/2', 'clear 0/3',
    ]);
    expect(radio.slots).toEqual({ '1/0': 'rev1', '1/1': 'rev2', '1/2': 'rev3' });
    expect(summarize(reports)).toEqual({ done: 3, copied: 0, failed: 0, uncertain: 0, untouched: 0 });
  });

  it('copy leaves the sources alone', async () => {
    const radio = fakeRadio(filled());
    await run('copy', plan(), radio.send);
    expect(radio.sent.every((request) => request.action === 'copy')).toBe(true);
    expect(radio.slots).toMatchObject(filled());
  });

  it('clear writes no other slot', async () => {
    const radio = fakeRadio(filled());
    await run('clear', planClear([source(1), source(3)]), radio.send);
    expect(radio.slots).toEqual({ '0/2': 'rev2' });
  });

  it('an uncertain copy keeps its source and stops the run', async () => {
    const radio = fakeRadio(filled());
    radio.send.mockImplementationOnce(async () => answer())
      .mockImplementationOnce(async () => answer())
      .mockImplementationOnce(async () => answer({ outcome: 'uncertain', reason: 'no_answer' }));
    const reports = await run('move', plan(), radio.send);
    expect(reports.map((report) => report.state)).toEqual(['done', 'uncertain', 'untouched']);
    expect(radio.send).toHaveBeenCalledTimes(3);
    expect(radio.slots['0/2']).toBe('rev2');
  });

  it('a source that could not be cleared is reported as being in both places', async () => {
    const radio = fakeRadio(filled());
    radio.send.mockImplementationOnce(async () => answer())
      .mockImplementationOnce(async () => answer({ outcome: 'refused', reason: 'radio_refused' }));
    const reports = await run('move', plan(), radio.send);
    expect(reports.map((report) => report.state)).toEqual(['copied', 'untouched', 'untouched']);
  });

  it('an uncertain clear of a moved channel stays uncertain', async () => {
    const radio = fakeRadio(filled());
    radio.send.mockImplementationOnce(async () => answer())
      .mockImplementationOnce(async () => answer({ outcome: 'uncertain', reason: 'no_answer' }));
    expect((await run('move', plan(), radio.send))[0].state).toBe('uncertain');
  });

  it('a slot changed meanwhile stops the run with nothing overwritten', async () => {
    const radio = fakeRadio({ ...filled(), '1/0': 'someone else' });
    const reports = await run('move', plan(), radio.send);
    expect(reports.map((report) => report.state)).toEqual(['failed', 'untouched', 'untouched']);
    expect(radio.slots).toEqual({ ...filled(), '1/0': 'someone else' });
  });

  it('stops before the next channel, never between copy and clear', async () => {
    const radio = fakeRadio(filled());
    const reports = await run('move', plan(), radio.send, () => radio.sent.length > 0);
    expect(reports.map((report) => report.state)).toEqual(['done', 'untouched', 'untouched']);
  });
});

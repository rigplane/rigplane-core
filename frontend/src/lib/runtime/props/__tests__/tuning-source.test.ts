/**
 * MOR-5861 — one answer to "VFO or memory" for a radio that reports it
 * (FTX-1) and for one that only acknowledges our select (IC-705, IC-7300).
 */
import { afterEach, describe, expect, it } from 'vitest';
import { memoryChannelTag, tuningSourceView } from '../panel-props';
import { publishMemoryNames } from '../../memory-names.svelte';
import type { MemoryEntryDto } from '$lib/types/memory-list';

type Tuning = NonNullable<Parameters<typeof tuningSourceView>[0]>;

const SILENT: Tuning = { tuningSource: null, memoryChannel: null, memoryChannelName: null, active: 'MAIN' };
/** What Core publishes after an acknowledged recall on an Icom radio. */
const RECALLED: Tuning = {
  ...SILENT, lastCommandedSource: 'memory', lastRecalledGroup: 12, lastRecalledChannel: 4,
};
const entry = (group: number, channel: number, name: string): MemoryEntryDto =>
  ({ group, channel, empty: false, status: 'stored', name }) as MemoryEntryDto;

afterEach(() => publishMemoryNames([], null, null));

describe('tuningSourceView (MOR-5861)', () => {
  it('answers from the acknowledged recall and says who selected it', () => {
    expect(tuningSourceView(RECALLED)).toEqual({
      source: 'memory', selectedBy: 'rigplane', channel: 4, name: null,
    });
    expect(memoryChannelTag(RECALLED)).toEqual({
      channel: 4, name: null, text: 'MEM 4', forms: ['MEM 4', 'M4'], selectedByRigPlane: true,
    });
  });

  it('names the channel from the list of its own group only', () => {
    publishMemoryNames([entry(0, 4, 'Bayview'), entry(12, 4, ' Harbour Net ')], null, null);
    expect(memoryChannelTag(RECALLED)?.text).toBe('MEM 4 · Harbour Net');
    publishMemoryNames([entry(0, 4, 'Bayview')], null, null);
    expect(memoryChannelTag(RECALLED)?.text).toBe('MEM 4');
  });

  it('scopes a rigplane-selected name to the radio that published it', () => {
    // Radio A on the interactive layout publishes its book; the tag names
    // the recalled channel from that radio's list.
    publishMemoryNames([entry(12, 4, 'Harbour Net')], 1, 10);
    expect(memoryChannelTag({ ...RECALLED, providerGeneration: 1 }, 10)?.text)
      .toBe('MEM 4 · Harbour Net');
    // The page then switches to Dual SDR Face on radio B, whose read-only
    // host publishes nothing. Radio B reports a recall of the same group
    // and channel with no name: the face must not show radio A's label.
    expect(memoryChannelTag({ ...RECALLED, providerGeneration: 2 }, 10)).toEqual({
      channel: 4, name: null, text: 'MEM 4', forms: ['MEM 4', 'M4'], selectedByRigPlane: true,
    });
    // Radio A coming back still reads its own names.
    expect(memoryChannelTag({ ...RECALLED, providerGeneration: 1 }, 10)?.text)
      .toBe('MEM 4 · Harbour Net');
  });

  it('never answers a new control session that reuses the same generation', () => {
    // The generation counter restarts from zero in every StateStore
    // instance, so after a reconnect to another server the generation alone
    // cannot tell the two stations apart — the control session must.
    publishMemoryNames([entry(12, 4, 'Harbour Net')], 1, 10);
    expect(memoryChannelTag({ ...RECALLED, providerGeneration: 1 }, 11)).toEqual({
      channel: 4, name: null, text: 'MEM 4', forms: ['MEM 4', 'M4'], selectedByRigPlane: true,
    });
    // The previous session still reads its own names.
    expect(memoryChannelTag({ ...RECALLED, providerGeneration: 1 }, 10)?.text)
      .toBe('MEM 4 · Harbour Net');
  });

  it('lets the report of the radio win over what was commanded', () => {
    const reported = { ...RECALLED, tuningSource: 'memory', memoryChannel: 25, memoryChannelName: 'Cape Coral' };
    expect(memoryChannelTag(reported)).toEqual({
      channel: 25, name: 'Cape Coral', text: 'MEM 25 · Cape Coral',
      forms: ['MEM 25 · Cape Coral', 'MEM 25', 'M25'],
    });
    expect(memoryChannelTag({ ...RECALLED, tuningSource: 'vfo' })).toBeNull();
    // A source this client does not know is not answered from our command.
    expect(tuningSourceView({ ...RECALLED, tuningSource: 'satellite' })).toBeNull();
  });

  it('shows the mode without a number when no channel was named', () => {
    expect(memoryChannelTag({ ...RECALLED, lastRecalledGroup: null, lastRecalledChannel: null }))
      .toMatchObject({ channel: null, forms: ['MEM'], selectedByRigPlane: true });
  });

  it.each([
    ['nothing was commanded', SILENT],
    ['the claim was withdrawn', { ...SILENT, lastCommandedSource: null }],
    ['SUB is active', { ...RECALLED, active: 'SUB' as const }],
  ])('claims nothing when %s', (_label, state) => {
    expect(tuningSourceView(state)).toBeNull();
    expect(memoryChannelTag(state)).toBeNull();
  });
});

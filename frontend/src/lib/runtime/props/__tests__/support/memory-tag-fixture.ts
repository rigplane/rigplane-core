/**
 * MOR-5853 — the memory tag for the tests that mount a face with it.
 *
 * Built by the one derivation (`panel-props.ts::memoryChannelTag`), never
 * spelled out by hand: a hand-written tag goes stale the moment the
 * derivation changes a form, and every face test would keep passing on a
 * shape the product no longer produces.
 */
import { memoryChannelTag } from '../../panel-props';
import type { MemoryChannelTag, ServerState } from '$lib/types/state';

type MemoryTuning = Pick<ServerState, 'tuningSource' | 'memoryChannel' | 'memoryChannelName'>;

/** Owner-observed FTX-1 state (2026-12-17): memory mode, channel 25 "Cape Coral". */
export const CAPE_CORAL: MemoryTuning = {
  tuningSource: 'memory', memoryChannel: 25, memoryChannelName: 'Cape Coral',
};

/** The tag exactly as the one derivation builds it from the tuning leaves. */
export function memoryTagFixture(tuning: MemoryTuning): MemoryChannelTag {
  const tag = memoryChannelTag(tuning);
  if (tag === null) throw new TypeError(`the fixture state yields no memory tag: ${JSON.stringify(tuning)}`);
  return tag;
}

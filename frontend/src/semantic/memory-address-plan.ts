/**
 * The exact address plan of moving, copying or clearing channels (MOR-6207):
 * pure functions, no radio and no DOM. The window shows this plan first and
 * the run carries out exactly these steps, so the numbers the operator
 * confirmed are the numbers that are written.
 */
import { EMPTY_REVISION, type MemorySlotRef } from '../lib/types/memory-change';
import type { MemoryRow } from './memory-window-model';

/** A slot the book has read: stored, empty, or known only to be occupied. */
export interface KnownSlot {
  group: number;
  channel: number;
  /** `"empty"`, the record's revision, or null when it cannot be read. */
  revision: string | null;
}

export interface PlanSource extends MemorySlotRef {
  row: MemoryRow;
}

export interface PlanStep {
  source: PlanSource;
  /** Null: clear the source, nothing is written anywhere else. */
  target: { group: number; channel: number } | null;
}

export type AddressPlan =
  | { ok: true; steps: PlanStep[] }
  /** Fewer confirmed free numbers than channels to place. */
  | { ok: false; free: number; needed: number };

/**
 * Places `sources`, in the order given, on the free numbers of one group from
 * `from` upwards. Only a slot the radio itself reported empty is free: an
 * unread or unreadable one never is. The sources' own numbers are not reused
 * within the same run — they are still occupied until their copy is verified.
 */
export function planTransfer(
  sources: readonly PlanSource[],
  slots: readonly KnownSlot[],
  group: number,
  from: number,
): AddressPlan {
  const free = slots
    .filter((slot) => slot.group === group && slot.channel >= from && slot.revision === EMPTY_REVISION)
    .map((slot) => slot.channel)
    .sort((a, b) => a - b);
  if (free.length < sources.length) return { ok: false, free: free.length, needed: sources.length };
  return {
    ok: true,
    steps: sources.map((source, index) => ({ source, target: { group, channel: free[index] } })),
  };
}

/** Clearing several channels: the same steps, with no destination. */
export function planClear(sources: readonly PlanSource[]): PlanStep[] {
  return sources.map((source) => ({ source, target: null }));
}

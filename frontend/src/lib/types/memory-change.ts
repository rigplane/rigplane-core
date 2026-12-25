/**
 * The `memory_change` command (MOR-6206): one checked change of one stored
 * radio channel. Mirrors `MemoryChangeRequest` / `MemoryChangePayload` in
 * `src/rigplane/web/memory_api.py`.
 */
import type { MemoryEntryDto } from './memory-list';

/** The changed fields only; a field left out keeps its stored value. */
export interface MemoryEditDto {
  name?: string;
  frequencyHz?: number;
  mode?: string;
  filter?: number;
  dataMode?: boolean;
  duplex?: 'simplex' | 'plus' | 'minus';
  offsetHz?: number;
  toneMode?: string;
  toneCentiHz?: number;
  tsqlCentiHz?: number;
  dtcsCode?: number;
}

/** One slot as the client last saw it. `revision` is `"empty"` when it was. */
export interface MemorySlotRef {
  group: number;
  channel: number;
  revision: string;
}

export type MemoryChangeAction =
  | { action: 'edit'; edit: MemoryEditDto }
  | { action: 'copy'; source: MemorySlotRef }
  | { action: 'restore'; revision: string }
  | { action: 'clear' };

export type MemoryChangeRequest = {
  group: number;
  channel: number;
  expected: string;
} & MemoryChangeAction;

export type MemoryChangeOutcome =
  | 'done' | 'changed' | 'unreadable' | 'refused' | 'uncertain' | 'not_sent';

export interface MemoryChangeDto {
  outcome: MemoryChangeOutcome;
  /** A code; `changeMessage` words it. An unknown one is shown as a plain failure. */
  reason: string | null;
  detail: string | null;
  entry: MemoryEntryDto | null;
  revision: string | null;
  /** The replaced record, kept by the server for `restore`. */
  keptRevision: string | null;
}

/** Sends one change and resolves with how it ended; it never rejects. */
export type SendMemoryChange = (request: MemoryChangeRequest) => Promise<MemoryChangeDto>;

export const EMPTY_REVISION = 'empty';

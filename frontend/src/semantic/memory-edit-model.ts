/**
 * The draft of the "Edit channel" window (MOR-6206): text fields from a
 * stored entry, and back to the changed fields only. What the server's record
 * can hold is the server's to decide; this checks what can be read as a value.
 */
import type { MemoryEditDto } from '../lib/types/memory-change';
import type { MemoryEntryDto } from '../lib/types/memory-list';
import { formatFrequencyText } from './memory-window-model';

export interface MemoryDraft {
  name: string;
  frequency: string;
  mode: string;
  filter: string;
  dataMode: boolean;
  duplex: string;
  offsetKhz: string;
  toneMode: string;
  /** Hz with one decimal; one box serves TONE and TSQL. */
  toneHz: string;
  dtcs: string;
}

export type DraftField = keyof MemoryDraft;

export type DraftResult =
  | { ok: true; edit: MemoryEditDto }
  | { ok: false; field: DraftField };

/** `145.250 000`, `145,25` and `145.25` are MHz; null when it is not a number. */
export function parseMhz(text: string): number | null {
  const compact = text.replace(/\s/g, '').replace(',', '.');
  if (!/^\d{1,5}(\.\d{0,6})?$/.test(compact)) return null;
  const hz = Math.round(Number(compact) * 1_000_000);
  return hz > 0 ? hz : null;
}

function parseScaled(text: string, scale: number, pattern: RegExp): number | null {
  const compact = text.trim().replace(',', '.');
  return pattern.test(compact) ? Math.round(Number(compact) * scale) : null;
}

function storedTone(entry: MemoryEntryDto): number | null {
  return (entry.toneMode === 'tsql' ? entry.tsqlCentiHz : entry.toneCentiHz) ?? null;
}

export function draftFromEntry(entry: MemoryEntryDto): MemoryDraft {
  const tone = storedTone(entry);
  return {
    name: entry.name ?? '',
    frequency: entry.frequencyHz == null ? '' : formatFrequencyText(entry.frequencyHz),
    mode: entry.mode ?? '',
    filter: entry.filter == null ? '' : String(entry.filter),
    dataMode: entry.dataMode ?? false,
    duplex: entry.duplex ?? '',
    offsetKhz: entry.offsetHz == null ? '' : String(entry.offsetHz / 1000),
    toneMode: entry.toneMode ?? '',
    toneHz: tone === null ? '' : (tone / 100).toFixed(1),
    dtcs: entry.dtcsCode == null ? '' : String(entry.dtcsCode).padStart(3, '0'),
  };
}

/**
 * The fields the operator changed, or the first one that cannot be read.
 * A field that was not touched is never sent, so it is never rewritten.
 */
export function editFromDraft(entry: MemoryEntryDto, draft: MemoryDraft): DraftResult {
  const before = draftFromEntry(entry);
  const changed = (field: DraftField): boolean => draft[field] !== before[field];
  const edit: MemoryEditDto = {};

  if (changed('name')) edit.name = draft.name.trimEnd();
  if (changed('frequency')) {
    const hz = parseMhz(draft.frequency);
    if (hz === null) return { ok: false, field: 'frequency' };
    if (hz !== entry.frequencyHz) edit.frequencyHz = hz;
  }
  if (changed('mode')) edit.mode = draft.mode;
  if (changed('filter')) edit.filter = Number(draft.filter);
  if (changed('dataMode')) edit.dataMode = draft.dataMode;
  if (changed('duplex')) edit.duplex = draft.duplex as MemoryEditDto['duplex'];
  if (changed('offsetKhz')) {
    const hz = parseScaled(draft.offsetKhz, 1000, /^\d{1,5}(\.\d)?$/);
    if (hz === null) return { ok: false, field: 'offsetKhz' };
    edit.offsetHz = hz;
  }
  if (changed('toneMode')) edit.toneMode = draft.toneMode;
  if (draft.toneMode === 'tone' || draft.toneMode === 'tsql') {
    // One box, two stored values: the box belongs to the chosen tone mode.
    const centiHz = parseScaled(draft.toneHz, 100, /^\d{2,3}(\.\d)?$/);
    if (centiHz === null) return { ok: false, field: 'toneHz' };
    const stored = draft.toneMode === 'tsql' ? entry.tsqlCentiHz : entry.toneCentiHz;
    if (centiHz !== stored) {
      if (draft.toneMode === 'tsql') edit.tsqlCentiHz = centiHz;
      else edit.toneCentiHz = centiHz;
    }
  }
  if (draft.toneMode === 'dtcs' && changed('dtcs')) {
    if (!/^[0-7]{1,3}$/.test(draft.dtcs) || Number(draft.dtcs) === 0) return { ok: false, field: 'dtcs' };
    edit.dtcsCode = Number(draft.dtcs);
  }
  return { ok: true, edit };
}

import type { MemoryEntryDto, MemorySlotStatus } from '../lib/types/memory-list';

/**
 * One slot's read state (MOR-6209): the server's `status` when present, the
 * `empty` flag for older servers that send none, and `unreadable` for a
 * status the window does not know. A `stored` entry renders as a channel with
 * Recall; an `unreadable` one as a row marked Unreadable that offers no
 * action, so it is never offered as a free slot for Store.
 */
export function slotStatus(entry: MemoryEntryDto): MemorySlotStatus {
  if (entry.status === 'stored' || entry.status === 'empty' || entry.status === 'unreadable') {
    return entry.status;
  }
  if (entry.status !== undefined) return 'unreadable';
  return entry.empty ? 'empty' : 'stored';
}

/** Short repeater text for one stored channel: shift and offset, e.g. `+0.600`. */
export function formatShift(entry: MemoryEntryDto): string {
  if (entry.duplex !== 'plus' && entry.duplex !== 'minus') return '';
  const sign = entry.duplex === 'plus' ? '+' : '-';
  if (entry.offsetHz == null) return sign; // unknown (FTX-1: the offset is a band menu value)
  // The radio keeps 100 Hz: four decimals, trailing zero dropped, so 600 kHz reads `0.600`.
  const mhz = (entry.offsetHz / 1_000_000).toFixed(4);
  return `${sign}${mhz.endsWith('0') ? mhz.slice(0, -1) : mhz}`;
}

/** Tone text for one stored channel, e.g. `T 136.5`, `TSQL 88.5`, `DCS 023`; empty when off. */
export function formatTone(entry: MemoryEntryDto): string {
  const hz = (centi: number | null | undefined) => (centi == null ? '' : (centi / 100).toFixed(1));
  switch (entry.toneMode) {
    case 'tone': return `T ${hz(entry.toneCentiHz)}`.trim();
    case 'tsql': return `TSQL ${hz(entry.tsqlCentiHz)}`.trim();
    case 'dtcs': return entry.dtcsCode == null ? 'DCS' : `DCS ${String(entry.dtcsCode).padStart(3, '0')}`;
    case 'pr_freq': return 'PR FREQ';
    case 'rev_tone': return 'REV TONE';
    default: return '';
  }
}

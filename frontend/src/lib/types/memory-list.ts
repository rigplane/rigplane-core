/** `GET /api/v1/memories` (MOR-3627): the radio's stored memory channels, read-only. */

type ToneModeDto = 'off' | 'tone' | 'tsql' | 'dtcs' | 'pr_freq' | 'rev_tone';

type DuplexDto = 'simplex' | 'plus' | 'minus';

/**
 * One slot's read state (MOR-6209): `stored` is a decoded record, `empty`
 * is the radio's own "nothing here" answer for that address, `unreadable`
 * is a slot the radio answered but whose record cannot be decoded.
 * Optional for older servers, which send no `status`: the window derives
 * it from `empty` then.
 */
export type MemorySlotStatus = 'stored' | 'empty' | 'unreadable';

/**
 * What one stored record of the radio carries (MOR-6209): the window hides
 * a column whose name is absent. Optional for older servers, which send no
 * `fields`: the window then shows the columns that carry values.
 */
export type MemoryField =
  | 'name' | 'frequency' | 'mode' | 'filter' | 'dataMode' | 'duplex'
  | 'offset' | 'toneMode' | 'tone' | 'tsql' | 'dtcs' | 'split';

/**
 * The second (TX/split) channel block of a stored entry (MOR-3648): what a
 * read-modify-write must not silently lose when the write API cannot set it.
 */
export interface MemoryBlockDto {
  frequencyHz: number;
  mode: string;
  filter: number;
  dataMode: boolean;
  duplex: DuplexDto | null;
  offsetHz: number;
  toneMode: ToneModeDto | null;
  toneCentiHz: number;
  tsqlCentiHz: number;
  dtcsCode: number;
  dtcsPolarity: number;
}

export interface MemoryEntryDto {
  group: number;
  channel: number;
  empty: boolean;
  status?: MemorySlotStatus;
  name?: string;
  frequencyHz?: number;
  mode?: string;
  dataMode?: boolean;
  duplex?: DuplexDto | null;
  offsetHz?: number | null;
  toneMode?: ToneModeDto | null;
  toneCentiHz?: number | null;
  tsqlCentiHz?: number | null;
  dtcsCode?: number | null;
  // MOR-3648: the fields a read-modify-write must not silently lose.
  filter?: number | null;
  dtcsPolarity?: number | null;
  split?: boolean;
  txBlock?: MemoryBlockDto | null;
  /** What `memory_change` must name (MOR-6206); absent when changes are off. */
  revision?: string;
}

export interface MemoryPageDto {
  addressing: 'group_channel' | 'band_channel' | 'channel';
  group: number;
  groups: { first: number; last: number };
  channels: { first: number; last: number };
  recall: boolean;
  fields?: MemoryField[];
  /** The fields an edit can take (MOR-6206); absent when changes are off. */
  editable?: MemoryField[];
  entries: MemoryEntryDto[];
}

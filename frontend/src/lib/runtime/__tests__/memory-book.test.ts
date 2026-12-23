import { describe, expect, it, vi } from 'vitest';
import { MemoryBookController, type MemoryBookStatus } from '../memory-list.svelte';
import type { MemoryEntryDto, MemoryField, MemoryPageDto } from '$lib/types/memory-list';

/**
 * MOR-6204: `vi.waitFor` polls on a 1 s wall clock, which the full suite
 * under load starves while the page's reply is still a few microtasks away
 * (the MOR-5212 pattern). Drive the microtask queue instead — the wait ends
 * when the read ends, not when a clock budget does.
 */
async function untilStatus(book: MemoryBookController, status: MemoryBookStatus): Promise<void> {
  for (let turn = 0; turn < 1_000 && book.status !== status; turn++) await Promise.resolve();
  expect(book.status).toBe(status);
}

const FIELDS: MemoryField[] = ['name', 'frequency', 'mode', 'toneMode', 'tone', 'duplex', 'offset'];

function pageOf(
  group: number,
  start: number,
  count: number,
  channelsLast: number,
  groupsLast: number,
  fields?: MemoryField[],
): MemoryPageDto {
  const entries: MemoryEntryDto[] = [];
  for (let channel = start; channel <= Math.min(start + count - 1, channelsLast); channel += 1) {
    entries.push(channel % 2 === 0
      ? { group, channel, empty: false, name: `CH${channel}`, frequencyHz: 146_000_000 + channel * 1000, mode: 'FM' }
      : { group, channel, empty: true });
  }
  return {
    addressing: 'group_channel',
    group,
    groups: { first: 0, last: groupsLast },
    channels: { first: 0, last: channelsLast },
    recall: true,
    fields,
    entries,
  };
}

type Request = { group?: number; start?: number; count?: number };

function fetchOf(channelsLast: number, groupsLast: number, fields?: MemoryField[]) {
  return vi.fn(async (request: Request) =>
    pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, channelsLast, groupsLast, fields));
}

describe('MemoryBookController', () => {
  it('reads every group page by page, at most 25 channels per request', async () => {
    const fetchPage = fetchOf(60, 1, FIELDS);
    const book = new MemoryBookController(fetchPage);
    book.load();
    await untilStatus(book, 'ready');

    expect(fetchPage.mock.calls.map(([request]) => request)).toEqual([
      { count: 25 },
      { group: 0, start: 25, count: 25 },
      { group: 0, start: 50, count: 25 },
      { group: 1, count: 25 },
      { group: 1, start: 25, count: 25 },
      { group: 1, start: 50, count: 25 },
    ]);
    expect(book.entries).toHaveLength(122);
    expect(book.fields).toEqual(FIELDS);
    expect(book.groups).toEqual({ first: 0, last: 1 });
    expect(book.recall).toBe(true);
    expect(book.readSlots).toBe(122);
    expect(book.totalSlots).toBe(122);
    expect(book.partial).toBe(false);
  });

  it('reads a single-group book for a channel-addressed radio', async () => {
    const fetchPage = fetchOf(3, 0);
    const book = new MemoryBookController(fetchPage);
    book.load();
    await untilStatus(book, 'ready');

    expect(fetchPage.mock.calls.map(([request]) => request)).toEqual([{ count: 25 }]);
    expect(book.entries).toHaveLength(4);
    expect(book.groups).toEqual({ first: 0, last: 0 });
  });

  it('reset stops the asking: no further request goes out and late pages are fenced', async () => {
    let release: ((page: MemoryPageDto) => void) | undefined;
    const fetchPage = vi.fn((request: Request) => {
      if (request.start === undefined && request.group === undefined) {
        return new Promise<MemoryPageDto>((resolve) => { release = resolve; });
      }
      return Promise.resolve(pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, 60, 1));
    });
    const book = new MemoryBookController(fetchPage);
    book.load();
    expect(fetchPage).toHaveBeenCalledTimes(1);
    book.reset();
    release?.(pageOf(0, 0, 25, 60, 1));
    await Promise.resolve();
    await Promise.resolve();
    expect(fetchPage).toHaveBeenCalledTimes(1);
    expect(book.status).toBe('idle');
    expect(book.entries).toHaveLength(0);
  });

  it('a failed page keeps the rows already read as partial, and retry resumes from it', async () => {
    const fetchPage = fetchOf(30, 0);
    fetchPage.mockImplementationOnce((request: Request) =>
      Promise.resolve(pageOf(0, request.start ?? 0, request.count ?? 25, 30, 0)));
    fetchPage.mockImplementationOnce(() => Promise.reject(new Error('timeout')));
    const book = new MemoryBookController(fetchPage);
    book.load();
    await untilStatus(book, 'error');

    expect(book.error).toBe('timeout');
    expect(book.partial).toBe(true);
    expect(book.entries).toHaveLength(25);

    book.retry();
    await untilStatus(book, 'ready');
    expect(fetchPage.mock.calls.map(([request]) => request)).toEqual([
      { count: 25 },
      { group: 0, start: 25, count: 25 },
      { group: 0, start: 25, count: 25 },
    ]);
    expect(book.entries).toHaveLength(31);
    expect(book.partial).toBe(false);
    expect(book.error).toBeNull();
  });

  it('a failed first page leaves no rows and no partial mark', async () => {
    const fetchPage = vi.fn(async () => { throw new Error('lost'); });
    const book = new MemoryBookController(fetchPage);
    book.load();
    await untilStatus(book, 'error');

    expect(book.partial).toBe(false);
    expect(book.entries).toHaveLength(0);
    expect(book.error).toBe('lost');
  });

  it('an empty continuation ends the group once — no group is read twice', async () => {
    // A sparse group: the radio reports channels 1..16 but answers only for
    // 1..8; the continuation page comes back empty.
    const fetchPage = vi.fn(async (request: Request): Promise<MemoryPageDto> => {
      const group = request.group ?? 0;
      const start = request.start ?? 1;
      if (start > (group === 0 ? 8 : 3)) {
        return {
          addressing: 'group_channel', group, groups: { first: 0, last: 1 },
          channels: { first: 1, last: group === 0 ? 16 : 3 }, recall: true, entries: [],
        };
      }
      const entries: MemoryEntryDto[] = Array.from(
        { length: group === 0 ? Math.min(8 - start + 1, 25) : 3 - start + 1 },
        (_, i) => ({ group, channel: start + i, empty: false, name: `G${group}C${start + i}` }),
      );
      return {
        addressing: 'group_channel', group, groups: { first: 0, last: 1 },
        channels: { first: 1, last: group === 0 ? 16 : 3 }, recall: true, entries,
      };
    });
    const book = new MemoryBookController(fetchPage);
    book.load();
    await untilStatus(book, 'ready');

    const group1Calls = fetchPage.mock.calls.filter(([request]) => request.group === 1);
    expect(group1Calls).toHaveLength(1);
    expect(book.entries.filter((entry) => entry.group === 1)).toHaveLength(3);
    expect(book.entries.filter((entry) => entry.group === 0)).toHaveLength(8);
  });

  it('a page that never advances past the requested start ends the read instead of looping', async () => {
    // A fake that answers every request with the same first page: without the
    // no-advance guard the loader asks for the next page forever. The fake
    // throws past a small bound, so the old code fails here instead of
    // hanging (and eating the heap) like the component suite did.
    const stuck: MemoryPageDto = {
      addressing: 'group_channel', group: 0, groups: { first: 0, last: 1 },
      channels: { first: 0, last: 2 }, recall: true,
      entries: [
        { group: 0, channel: 0, empty: false, name: 'A' },
        { group: 0, channel: 1, empty: true },
        { group: 0, channel: 2, empty: false, name: 'B' },
      ],
    };
    let calls = 0;
    const fetchPage = vi.fn(async (): Promise<MemoryPageDto> => {
      calls += 1;
      if (calls > 10) throw new Error('runaway: the loader asked past the bound');
      return stuck;
    });
    const book = new MemoryBookController(fetchPage);
    book.load();
    await untilStatus(book, 'ready');

    // The first page, then one attempt at the next group — then the read ends.
    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(book.entries).toHaveLength(3);
  });

  it('pause stops the asking and keeps the rows; resume continues from the page it stopped on (MOR-6204)', async () => {
    let release: (() => void) | undefined;
    let blocked = true;
    const fetchPage = vi.fn((request: Request): Promise<MemoryPageDto> => {
      if (request.group === 1 && blocked) {
        return new Promise<MemoryPageDto>((resolve) => {
          release = () => resolve(pageOf(1, 0, 25, 3, 1));
        });
      }
      return Promise.resolve(pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, 3, 1));
    });
    const book = new MemoryBookController(fetchPage);
    book.load();
    // Group 0 arrives; the read stops on group 1's hanging page.
    for (let turn = 0; turn < 1_000 && fetchPage.mock.calls.length < 2; turn++) await Promise.resolve();
    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(book.status).toBe('loading');

    book.pause();
    blocked = false;
    release?.(); // the in-flight page resolves late and is fenced off
    await Promise.resolve();
    await Promise.resolve();
    expect(book.status).toBe('paused');
    expect(book.entries).toHaveLength(4); // group 0 kept
    expect(fetchPage).toHaveBeenCalledTimes(2); // nothing new is asked while paused

    book.resume();
    await untilStatus(book, 'ready');
    expect(book.entries).toHaveLength(8);
    expect(fetchPage).toHaveBeenCalledTimes(3); // the paused page was re-asked
    expect(book.readSlots).toBe(8);
  });

  it('the chosen group is read first, then the rest wraps around (MOR-6204)', async () => {
    const fetchPage = fetchOf(3, 3, FIELDS); // groups 0..3, channels 0..3
    const book = new MemoryBookController(fetchPage);
    book.load();
    book.prioritize(2);
    await untilStatus(book, 'ready');

    expect(fetchPage.mock.calls.map(([request]) => request.group ?? 0)).toEqual([0, 2, 3, 1]);
    expect(book.entries).toHaveLength(16);
  });

  it('load restarts from the beginning and cancels the run in flight', async () => {
    const fetchPage = fetchOf(3, 0);
    const book = new MemoryBookController(fetchPage);
    book.load();
    await untilStatus(book, 'ready');
    book.load();
    await untilStatus(book, 'ready');
    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(book.entries).toHaveLength(4);
    expect(book.readSlots).toBe(4);
  });
});

describe('MemoryBookController — the background re-read (MOR-6204)', () => {
  /** A fake radio whose front-panel content the test can change between reads. */
  function frontPanel(channelsLast: number, groupsLast: number) {
    let stored = new Map<string, { name: string; frequencyHz: number }>();
    let last = channelsLast;
    const fetchPage = vi.fn(async (request: { group?: number; start?: number; count?: number }) => {
      const group = request.group ?? 0;
      const start = request.start ?? 0;
      const count = request.count ?? 25;
      const entries = [];
      for (let channel = start; channel <= Math.min(start + count - 1, last); channel += 1) {
        const hit = stored.get(`${group}/${channel}`);
        entries.push(hit === undefined
          ? { group, channel, empty: true }
          : { group, channel, empty: false, name: hit.name, frequencyHz: hit.frequencyHz, mode: 'FM' });
      }
      return {
        addressing: 'group_channel', group,
        groups: { first: 0, last: groupsLast }, channels: { first: 0, last },
        recall: true, entries,
      } as MemoryPageDto;
    });
    return {
      fetchPage,
      store: (group: number, channel: number, name: string) =>
        stored.set(`${group}/${channel}`, { name, frequencyHz: 146_000_000 + channel * 1000 }),
      clear: (group: number, channel: number) => stored.delete(`${group}/${channel}`),
      shrink: (next: number) => { last = next; },
    };
  }

  it('refresh keeps the rows until each page replaces them, then shows front-panel changes', async () => {
    const radio = frontPanel(30, 0);
    radio.store(0, 2, 'CH2');
    radio.store(0, 4, 'CH4');
    radio.store(0, 30, 'CH30');
    const book = new MemoryBookController(radio.fetchPage);
    book.load();
    await untilStatus(book, 'ready');
    const firstReadCalls = radio.fetchPage.mock.calls.length;

    // The operator edits channels on the radio's own front panel.
    radio.store(0, 2, 'RENAMED');
    radio.clear(0, 4);
    radio.shrink(29); // channel 30 is gone from the radio entirely

    book.refresh();
    // The read restarts WITHOUT blanking the list.
    expect(book.status).toBe('loading');
    expect(book.entries.length).toBeGreaterThan(0);
    expect(book.entries.find((entry) => entry.channel === 2)?.name).toBe('CH2');
    await untilStatus(book, 'ready');

    expect(radio.fetchPage.mock.calls.length).toBeGreaterThan(firstReadCalls);
    expect(book.entries.find((entry) => entry.channel === 2)?.name).toBe('RENAMED');
    expect(book.entries.find((entry) => entry.channel === 4)?.empty).toBe(true);
    expect(book.entries.some((entry) => entry.channel === 30)).toBe(false);
    expect(book.partial).toBe(false);
  });

  it('a paused mid-refresh continues through resume', async () => {
    const radio = frontPanel(60, 0);
    radio.store(0, 0, 'CH0');
    const book = new MemoryBookController(radio.fetchPage);
    book.load();
    await untilStatus(book, 'ready');
    book.refresh();
    book.pause();
    expect(book.status).toBe('paused');
    const callsAtPause = radio.fetchPage.mock.calls.length;
    book.refresh(); // a paused read continues, never restarts from scratch
    await untilStatus(book, 'ready');
    expect(radio.fetchPage.mock.calls.length).toBeGreaterThan(callsAtPause);
  });
});

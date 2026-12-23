import { describe, expect, it, vi } from 'vitest';
import { MemoryListController } from '../memory-list.svelte';
import type { MemoryEntryDto, MemoryPageDto } from '$lib/types/memory-list';

const slot = (channel: number, empty = true): MemoryEntryDto =>
  empty ? { group: 0, channel, empty } : { group: 0, channel, empty, name: `CH${channel}`, frequencyHz: 146_940_000, mode: 'FM' };

function pageOf(start: number, count: number, last = 5, group = 0): MemoryPageDto {
  const entries = Array.from({ length: Math.min(count, last - start + 1) }, (_, i) => slot(start + i, (start + i) % 2 === 1));
  return { addressing: 'group_channel', group, groups: { first: 0, last: 99 }, channels: { first: 0, last }, recall: true, entries: entries.map((entry) => ({ ...entry, group })) };
}

describe('MemoryListController', () => {
  it('loads only the first page and waits for an explicit loadMore before appending the next', async () => {
    const fetchPage = vi.fn(async (req: { group?: number; start?: number; count?: number }) => pageOf(req.start ?? 0, 2));
    const list = new MemoryListController(fetchPage);
    await list.load();
    expect(fetchPage.mock.calls.map(([req]) => req)).toEqual([{ group: undefined, count: 25 }]);
    expect(list.status).toBe('ready');
    expect(list.entries.map((e) => e.channel)).toEqual([0, 1]);
    expect(list.hasMore).toBe(true);
    expect(list.recall).toBe(true);
    expect(list.groups).toEqual({ first: 0, last: 99 });
    await Promise.resolve();
    expect(fetchPage).toHaveBeenCalledTimes(1);

    await list.loadMore();
    expect(fetchPage.mock.calls.map(([req]) => req)).toEqual([
      { group: undefined, count: 25 }, { group: 0, start: 2, count: 25 },
    ]);
    expect(list.entries.map((e) => e.channel)).toEqual([0, 1, 2, 3]);
    expect(list.status).toBe('ready');
    expect(list.hasMore).toBe(true);
    await Promise.resolve();
    expect(fetchPage).toHaveBeenCalledTimes(2);

    await list.loadMore();
    expect(fetchPage.mock.calls.at(-1)?.[0]).toEqual({ group: 0, start: 4, count: 25 });
    expect(list.entries.map((e) => e.channel)).toEqual([0, 1, 2, 3, 4, 5]);
    expect(list.hasMore).toBe(false);
    await list.loadMore();
    expect(fetchPage).toHaveBeenCalledTimes(3);
  });

  it('does not acquire via loadMore before the first page', async () => {
    const fetchPage = vi.fn(async () => pageOf(0, 2));
    const list = new MemoryListController(fetchPage);
    await list.loadMore();
    expect(fetchPage).not.toHaveBeenCalled();
  });

  it('allows only one page in flight and preserves entries until More settles', async () => {
    let settle: (page: MemoryPageDto) => void = () => undefined;
    const fetchPage = vi.fn(async () => pageOf(0, 2));
    const list = new MemoryListController(fetchPage);
    const first = list.load();
    await list.loadMore();
    expect(fetchPage).toHaveBeenCalledTimes(1);
    await first;
    fetchPage.mockImplementationOnce(() => new Promise((resolve) => { settle = resolve; }));
    const more = list.loadMore();
    expect(list.status).toBe('loading');
    expect(list.entries.map((e) => e.channel)).toEqual([0, 1]);
    expect(list.hasMore).toBe(true);
    await list.loadMore();
    expect(fetchPage).toHaveBeenCalledTimes(2);
    settle(pageOf(2, 2));
    await more;
    expect(list.entries.map((e) => e.channel)).toEqual([0, 1, 2, 3]);
    expect(list.status).toBe('ready');
  });

  it.each(['group', 'reload', 'reset'] as const)('%s cancels More and fences a late page', async (action) => {
    let signal: AbortSignal | undefined;
    let settle: (page: MemoryPageDto) => void = () => undefined;
    const fetchPage = vi.fn(async (req: { group?: number }, _signal?: AbortSignal) => pageOf(0, 2, 5, req.group ?? 0));
    const list = new MemoryListController(fetchPage);
    await list.load(7);
    fetchPage.mockImplementationOnce((_req, pendingSignal) => {
      signal = pendingSignal;
      return new Promise((resolve) => { settle = resolve; });
    });
    const more = list.loadMore();
    if (action === 'reset') list.reset();
    else await list.load(action === 'group' ? 8 : 7);
    expect(signal?.aborted).toBe(true);
    settle(pageOf(2, 2, 5, 7));
    await more;
    expect(list.entries.map((e) => e.channel)).toEqual(action === 'reset' ? [] : [0, 1]);
    expect(list.group).toBe(action === 'reset' ? null : action === 'group' ? 8 : 7);
    expect(list.status).toBe(action === 'reset' ? 'idle' : 'ready');
    expect(list.hasMore).toBe(action !== 'reset');
    expect(fetchPage).toHaveBeenCalledTimes(action === 'reset' ? 2 : 3);
    if (action !== 'reset') expect(fetchPage.mock.calls.at(-1)?.[0]).toEqual({ group: action === 'group' ? 8 : 7, count: 25 });
  });

  it('keeps a failed More page retryable without discarding the loaded page', async () => {
    const fetchPage = vi.fn(async (req: { group?: number; start?: number }) => pageOf(req.start ?? 0, 2, 5, req.group ?? 0));
    const list = new MemoryListController(fetchPage);
    await list.load(7);
    fetchPage.mockRejectedValueOnce(new Error('fetchMemoryPage: 503'));
    await list.loadMore();
    expect(list.status).toBe('error');
    expect(list.error).toBe('fetchMemoryPage: 503');
    expect(list.entries.map((e) => e.channel)).toEqual([0, 1]);
    expect(list.hasMore).toBe(true);
    await list.loadMore();
    expect(fetchPage.mock.calls.slice(1).map(([req]) => req)).toEqual([
      { group: 7, start: 2, count: 25 }, { group: 7, start: 2, count: 25 },
    ]);
    expect(list.entries.map((e) => e.channel)).toEqual([0, 1, 2, 3]);
    expect(list.status).toBe('ready');
    expect(list.error).toBeNull();
  });

  it('a continuation that does not advance past the requested start ends the list', async () => {
    // The server answers the continuation with the same first page: without
    // the no-advance guard every loadMore would ask for it again (MOR-6204).
    const first = pageOf(0, 2);
    const fetchPage = vi.fn(async () => first);
    const list = new MemoryListController(fetchPage);
    await list.load();
    expect(list.hasMore).toBe(true);
    await list.loadMore();
    expect(list.hasMore).toBe(false);
    expect(fetchPage).toHaveBeenCalledTimes(2);
  });

  it('has no more pages after an empty page', async () => {
    const fetchPage = vi.fn(async () => pageOf(0, 0));
    const list = new MemoryListController(fetchPage);
    await list.load();
    expect(list.hasMore).toBe(false);
    await list.loadMore();
    expect(fetchPage).toHaveBeenCalledTimes(1);
  });

  it('shows a failure and keeps no half list as ready', async () => {
    const list = new MemoryListController(async () => { throw new Error('fetchMemoryPage: 503'); });
    await list.load();
    expect(list.status).toBe('error');
    expect(list.error).toBe('fetchMemoryPage: 503');
  });

  it('a newer load wins over the one still in flight', async () => {
    const release: Array<() => void> = [];
    const fetchPage = vi.fn((req: { group?: number }, signal?: AbortSignal) => new Promise<MemoryPageDto>((resolve, reject) => {
      signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
      release.push(() => resolve(pageOf(0, 10, 1, req.group ?? 0)));
    }));
    const list = new MemoryListController(fetchPage);
    const first = list.load(1);
    const second = list.load(2);
    release.at(-1)?.();
    await Promise.all([first, second]);
    expect(list.group).toBe(2);
    expect(list.status).toBe('ready');
  });

  it('a response that settles after cancellation never repopulates the list', async () => {
    let settle: (page: MemoryPageDto) => void = () => undefined;
    const fetchPage = vi.fn(() => new Promise<MemoryPageDto>((resolve) => { settle = resolve; }));
    const list = new MemoryListController(fetchPage); // ignores the abort signal, like a response already in flight
    const loading = list.load(1);
    list.reset();
    settle(pageOf(0, 10, 1, 1));
    await loading;
    expect(list.status).toBe('idle');
    expect(list.entries).toEqual([]);
    expect(fetchPage).toHaveBeenCalledTimes(1);
  });

  it('an older load that settles late is not mixed into the newer one', async () => {
    const settles: Array<(page: MemoryPageDto) => void> = [];
    const fetchPage = vi.fn(() => new Promise<MemoryPageDto>((resolve) => { settles.push(resolve); }));
    const list = new MemoryListController(fetchPage);
    const older = list.load(1);
    const newer = list.load(2);
    settles[1](pageOf(0, 10, 1, 2));
    settles[0](pageOf(0, 10, 1, 1));
    await Promise.all([older, newer]);
    expect(list.group).toBe(2);
    expect(list.entries.map((e) => e.group)).toEqual([2, 2]);
    expect(list.status).toBe('ready');
  });

  it('keeps the chosen group when its first page fails, so a retry asks for it again', async () => {
    const fetchPage = vi.fn(async (req: { group?: number }) => {
      if (req.group === 7) throw new Error('fetchMemoryPage: 503');
      return pageOf(0, 10, 1, req.group ?? 0);
    });
    const list = new MemoryListController(fetchPage);
    await list.load(0);
    await list.load(7);
    expect(list.status).toBe('error');
    expect(list.group).toBe(7);
    await list.load(list.group ?? undefined);
    expect(fetchPage.mock.calls.at(-1)?.[0].group).toBe(7);
  });

  it('a new radio starts from its default group, with the old radio\'s bounds cleared', async () => {
    let fail = false;
    const fetchPage = vi.fn(async (req: { group?: number }) => {
      if (fail) throw new Error('fetchMemoryPage: 503');
      return pageOf(0, 10, 1, req.group ?? 0);
    });
    const list = new MemoryListController(fetchPage);
    await list.load(7);
    list.reset();
    expect([list.group, list.groups, list.recall]).toEqual([null, null, false]);
    fail = true;
    await list.load();
    expect(list.status).toBe('error');
    expect(list.group).toBeNull();
    fail = false;
    await list.load(list.group ?? undefined);
    expect(fetchPage.mock.calls.at(-1)?.[0].group).toBeUndefined();
  });
});

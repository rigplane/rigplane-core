import { untrack } from 'svelte';
import type { MemoryAddressing } from '$lib/types/capabilities';
import type { MemoryEntryDto, MemoryField, MemoryPageDto } from '$lib/types/memory-list';

const PAGE_SIZE = 25;

export type MemoryListStatus = 'idle' | 'loading' | 'ready' | 'error';
type FetchPage = (request: { group?: number; start?: number; count?: number }, signal?: AbortSignal) => Promise<MemoryPageDto>;

/**
 * The radio's stored memory channels, read page by page (MOR-3627). Read-only:
 * nothing here writes to the radio; a newer `load` cancels the one in flight.
 */
export class MemoryListController {
  status = $state<MemoryListStatus>('idle');
  error = $state<string | null>(null);
  group = $state<number | null>(null);
  groups = $state<{ first: number; last: number } | null>(null);
  recall = $state(false);
  entries = $state<MemoryEntryDto[]>([]);
  #next = $state<number | null>(null);
  #abort: AbortController | null = null;
  readonly #fetchPage: FetchPage;

  constructor(fetchPage: FetchPage) {
    this.#fetchPage = fetchPage;
  }

  get hasMore(): boolean {
    return this.#next !== null;
  }

  load(group?: number): Promise<void> {
    this.entries = [];
    this.#next = null;
    this.group = group ?? null; // the selection survives a failed first page; omitted = the default
    return this.#loadPage({ group, count: PAGE_SIZE });
  }

  async loadMore(): Promise<void> {
    if (this.status === 'loading' || this.#next === null) return;
    await this.#loadPage({ group: this.group ?? undefined, start: this.#next, count: PAGE_SIZE });
  }

  async #loadPage(request: Parameters<FetchPage>[0]): Promise<void> {
    this.#abort?.abort();
    const abort = new AbortController();
    this.#abort = abort;
    const current = () => this.#abort === abort && !abort.signal.aborted;
    this.status = 'loading';
    this.error = null;
    try {
      const page = await this.#fetchPage(request, abort.signal);
      if (!current()) return;
      this.group = page.group;
      this.groups = page.groups;
      this.recall = page.recall;
      this.entries = [...this.entries, ...page.entries];
      const last = page.entries.at(-1)?.channel;
      // A stale page that does not advance past the requested start would ask
      // for the same page forever: stop instead (MOR-6204).
      const requestedStart = request.start ?? page.channels.first;
      this.#next = last !== undefined && last < page.channels.last && last + 1 > requestedStart
        ? last + 1
        : null;
      this.status = 'ready';
    } catch (error) {
      if (!current()) return;
      this.status = 'error';
      this.error = error instanceof Error ? error.message : String(error);
    }
  }

  reset(): void {
    this.#abort?.abort();
    this.#abort = null;
    this.status = 'idle';
    this.error = null;
    this.entries = [];
    this.#next = null;
    this.group = null;
    this.groups = null;
    this.recall = false;
  }
}

/**
 * Loads the list while `isReadable()` holds and cancels it when the host
 * component is destroyed or the radio stops being listable. Call in a component.
 */
export function trackMemoryList(controller: MemoryListController, isReadable: () => boolean): void {
  $effect(() => {
    if (isReadable()) void untrack(() => controller.load());
    return () => untrack(() => controller.reset());
  });
}

export type MemoryBookStatus = 'idle' | 'loading' | 'ready' | 'error';

/**
 * The whole memory book of the radio, read for the new Memory window
 * (MOR-6203): every group, page by page, at most PAGE_SIZE channels per
 * request, rows appended as they arrive. Read-only, like
 * `MemoryListController` above — nothing here writes to the radio.
 * `reset()` stops the asking; a failed request keeps the rows already read
 * (`partial`) and `retry()` resumes from the failed page.
 */
export class MemoryBookController {
  status = $state<MemoryBookStatus>('idle');
  error = $state<string | null>(null);
  /** The read stopped on a failed request and keeps the rows already read. */
  partial = $state(false);
  entries = $state<MemoryEntryDto[]>([]);
  /** The record layout of THIS radio (MOR-6209); undefined on an older server. */
  fields = $state<readonly MemoryField[] | undefined>(undefined);
  addressing = $state<MemoryAddressing>('channel');
  recall = $state(false);
  groups = $state<{ first: number; last: number } | null>(null);
  /** Slots read / slot span, for the progress line. */
  readSlots = $state(0);
  totalSlots = $state(0);
  #abort: AbortController | null = null;
  /** Pending requests; the head is the page in flight or the failed page. */
  #queue: Array<{ group?: number; start?: number }> = [];
  readonly #fetchPage: FetchPage;

  constructor(fetchPage: FetchPage) {
    this.#fetchPage = fetchPage;
  }

  load(): void {
    this.#abort?.abort();
    this.entries = [];
    this.fields = undefined;
    this.recall = false;
    this.groups = null;
    this.readSlots = 0;
    this.totalSlots = 0;
    this.partial = false;
    this.error = null;
    this.#queue = [{}]; // the first page names the default group and the spans
    void this.#run();
  }

  retry(): void {
    if (this.status !== 'error') return;
    this.error = null;
    void this.#run();
  }

  reset(): void {
    this.#abort?.abort();
    this.#abort = null;
    this.#queue = [];
    this.status = 'idle';
    this.error = null;
    this.partial = false;
    this.entries = [];
    this.fields = undefined;
    this.recall = false;
    this.groups = null;
    this.readSlots = 0;
    this.totalSlots = 0;
  }

  async #run(): Promise<void> {
    this.#abort?.abort();
    const abort = new AbortController();
    this.#abort = abort;
    const current = () => this.#abort === abort && !abort.signal.aborted;
    this.status = 'loading';
    try {
      while (this.#queue.length > 0) {
        const request = this.#queue[0];
        const page = await this.#fetchPage({ ...request, count: PAGE_SIZE }, abort.signal);
        if (!current()) return;
        this.#queue.shift();
        if (request.group !== undefined && page.group !== request.group) {
          // The server answered for another group: the requested group has no
          // page here. Skip its rows and move past the requested group, so a
          // fake that repeats one page cannot loop forever (MOR-6204).
          this.#recordSpans(page);
          this.#advancePast(request.group, page);
          continue;
        }
        this.#acceptPage(page);
        this.#enqueueRest(page, request);
      }
      this.partial = false; // a completed read is complete again
      this.status = 'ready';
    } catch (error) {
      if (!current()) return;
      this.status = 'error';
      this.partial = this.entries.length > 0;
      this.error = error instanceof Error ? error.message : String(error);
    }
  }

  #acceptPage(page: MemoryPageDto): void {
    this.#recordSpans(page);
    this.entries = [...this.entries, ...page.entries];
    this.readSlots += page.entries.length;
  }

  #recordSpans(page: MemoryPageDto): void {
    this.addressing = page.addressing;
    this.groups = page.groups;
    this.recall = page.recall;
    if (page.fields !== undefined) this.fields = page.fields;
    // The span is uniform across groups on the shipped profiles (the record
    // layout is per radio), so the last page's spans size the whole book.
    this.totalSlots = (page.groups.last - page.groups.first + 1)
      * (page.channels.last - page.channels.first + 1);
  }

  #advancePast(group: number, page: MemoryPageDto): void {
    if (group < page.groups.last) {
      this.#queue.push({ group: group + 1 });
    }
  }

  #enqueueRest(page: MemoryPageDto, request: { group?: number; start?: number }): void {
    const last = page.entries.at(-1)?.channel;
    if (last !== undefined && last < page.channels.last) {
      // A stale page that does not advance past the requested start would ask
      // for the same page forever: end the group instead (MOR-6204).
      const requestedStart = request.start ?? page.channels.first;
      if (last + 1 > requestedStart) {
        this.#queue.push({ group: page.group, start: last + 1 });
        return;
      }
    }
    // The group is done — also when a continuation came back empty. Move to
    // the next group exactly once; the queue never holds more than one
    // group's pages, so nothing can be enqueued twice.
    this.#advancePast(page.group, page);
  }
}

import type { MemoryAddressing } from '$lib/types/capabilities';
import type { MemoryEntryDto, MemoryField, MemoryPageDto } from '$lib/types/memory-list';

const PAGE_SIZE = 25;

type FetchPage = (request: { group?: number; start?: number; count?: number }, signal?: AbortSignal) => Promise<MemoryPageDto>;

export type MemoryBookStatus = 'idle' | 'loading' | 'paused' | 'ready' | 'error';

/**
 * The whole memory book of the radio, read for the new Memory window
 * (MOR-6203): every group, page by page, at most PAGE_SIZE channels per
 * request, rows appended as they arrive. Read-only — nothing here writes to
 * the radio.
 * `reset()` stops the asking and drops the rows (a radio or connection
 * change); `pause()` stops the asking but KEEPS the rows, so the window can
 * close and reopen where the read stopped (MOR-6204). A failed request keeps
 * the rows already read (`partial`) and `retry()` resumes from the failed
 * page. `prioritize()` moves a chosen group to the front of the read.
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
  /** Groups whose read finished; drives the wrap-around and `prioritize`. */
  #readGroups = new Set<number>();
  /** The group the operator asked to read first (MOR-6204). */
  #pendingGroup: number | null = null;
  /**
   * MOR-6204: true while a `refresh()` re-read runs — the shown rows stay
   * until each page replaces them, so channels changed on the radio's own
   * front panel appear without the list ever blanking.
   */
  #refreshing = false;
  /** Keys the current refresh pass re-read in `#refreshGroup` so far. */
  #refreshSeen = new Set<string>();
  /** The group the current refresh pass is re-reading. */
  #refreshGroup: number | null = null;
  readonly #fetchPage: FetchPage;

  constructor(fetchPage: FetchPage) {
    this.#fetchPage = fetchPage;
  }

  load(): void {
    this.#abort?.abort();
    this.#refreshing = false;
    this.entries = [];
    this.fields = undefined;
    this.recall = false;
    this.groups = null;
    this.readSlots = 0;
    this.totalSlots = 0;
    this.partial = false;
    this.error = null;
    this.#readGroups.clear();
    this.#pendingGroup = null;
    this.#queue = [{}]; // the first page names the default group and the spans
    void this.#run();
  }

  retry(): void {
    if (this.status !== 'error') return;
    this.error = null;
    void this.#run();
  }

  /**
   * MOR-6204: the window closes — stop asking but keep the rows and the
   * queue, so a reopen continues where the read stopped.
   */
  pause(): void {
    if (this.status !== 'loading') return;
    this.#abort?.abort();
    this.#abort = null;
    this.status = 'paused';
  }

  /** Continues a paused read from the page it stopped on. */
  resume(): void {
    if (this.status !== 'paused') return;
    void this.#run();
  }

  /**
   * MOR-6204: a fully read list is read AGAIN in the background — channels
   * changed on the radio's own front panel must appear on reopen. The shown
   * rows stay until each page replaces them (upsert by group/channel, and a
   * group whose re-read finished drops the rows the radio no longer
   * reports); closing still stops the asking through `pause()`. A paused
   * first read simply continues instead.
   */
  refresh(): void {
    if (this.status === 'paused' && this.#queue.length > 0) {
      this.resume();
      return;
    }
    if (this.status !== 'ready') return;
    this.#abort?.abort();
    this.error = null;
    this.#refreshing = true;
    this.#refreshSeen.clear();
    this.#refreshGroup = null;
    this.#readGroups.clear();
    this.#pendingGroup = null;
    this.readSlots = 0;
    this.#queue = [{}];
    void this.#run();
  }

  /**
   * MOR-6204: the operator chose a group — read that group next, then the
   * rest. A group already read is listed and needs no priority.
   */
  prioritize(group: number): void {
    if (this.#readGroups.has(group)) return;
    if (this.status !== 'loading' && this.status !== 'paused' && this.status !== 'error') return;
    this.#pendingGroup = group;
  }

  reset(): void {
    this.#abort?.abort();
    this.#abort = null;
    this.#queue = [];
    this.#readGroups.clear();
    this.#pendingGroup = null;
    this.#refreshing = false;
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
          this.#readGroups.add(request.group);
          this.#enqueueNextGroup(request.group);
          continue;
        }
        this.#acceptPage(page);
        this.#enqueueRest(page, request);
      }
      this.partial = false; // a completed read is complete again
      this.#refreshing = false;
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
    if (this.#refreshing) {
      // A background re-read REPLACES the page's rows: the shown rows stay
      // until their page arrives, then the radio's fresh answer wins.
      if (this.#refreshGroup !== page.group) {
        this.#refreshGroup = page.group;
        this.#refreshSeen.clear();
      }
      const byKey = new Map(this.entries.map((entry) => [`${entry.group}/${entry.channel}`, entry]));
      for (const entry of page.entries) {
        const key = `${entry.group}/${entry.channel}`;
        byKey.set(key, entry);
        this.#refreshSeen.add(key);
      }
      this.entries = [...byKey.values()];
      this.readSlots += page.entries.length;
      return;
    }
    // A stale page can repeat rows the book already holds (a fake that
    // ignores `start` answers the continuation with the same page): the
    // window keys rows by group/channel, so a repeated row would crash the
    // render — keep the first copy (MOR-6204).
    const seen = new Set(this.entries.map((entry) => `${entry.group}/${entry.channel}`));
    const fresh = page.entries.filter((entry) => {
      const key = `${entry.group}/${entry.channel}`;
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
    this.entries = [...this.entries, ...fresh];
    this.readSlots += fresh.length;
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

  /**
   * The next group to read after `after`: the operator's chosen group first
   * (MOR-6204), then the unread groups in order, wrapping around to the ones
   * a priority jump skipped. Null when every group was read.
   */
  #enqueueNextGroup(after: number): void {
    const bounds = this.groups;
    if (bounds === null) return;
    if (this.#pendingGroup !== null) {
      const chosen = this.#pendingGroup;
      this.#pendingGroup = null;
      if (!this.#readGroups.has(chosen)) {
        this.#queue.push({ group: chosen });
        return;
      }
    }
    for (let group = after + 1; group <= bounds.last; group += 1) {
      if (!this.#readGroups.has(group)) {
        this.#queue.push({ group });
        return;
      }
    }
    for (let group = bounds.first; group <= after; group += 1) {
      if (!this.#readGroups.has(group)) {
        this.#queue.push({ group });
        return;
      }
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
    if (this.#refreshing && this.#refreshGroup === page.group) {
      // A re-read group replaces the old rows wholesale: channels the radio
      // no longer reports (cleared on its front panel) disappear here.
      const seen = this.#refreshSeen;
      this.entries = this.entries.filter(
        (entry) => entry.group !== page.group || seen.has(`${entry.group}/${entry.channel}`),
      );
      this.#refreshSeen.clear();
      this.#refreshGroup = null;
    }
    this.#readGroups.add(page.group);
    this.#enqueueNextGroup(page.group);
  }
}

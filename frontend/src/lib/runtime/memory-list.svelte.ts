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
 * the rows already read (`partial`), never blocks the groups after it, and
 * `retry()` resumes from the failed pages. `prioritize()` moves a chosen
 * group to the front of the read.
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
  /**
   * MOR-6205: the channel span of THIS radio (uniform across groups, like
   * the group span) — the Store picker's range. Null until the first page.
   */
  channels = $state<{ first: number; last: number } | null>(null);
  /** Slots read / slot span, for the progress line. */
  readSlots = $state(0);
  totalSlots = $state(0);
  /**
   * MOR-6204: the groups whose last page failed, in read order. One page
   * that keeps failing never blocks the groups after it — the read moves on
   * and `retry()` re-asks these. The window reads this to say "could not be
   * read" for a failed group, never "nothing found".
   */
  failedGroups = $state<readonly number[]>([]);
  #abort: AbortController | null = null;
  /** Pending requests; the head is the page in flight. */
  #queue: Array<{ group?: number; start?: number }> = [];
  /** The failed requests `retry()` re-asks, in the order they failed. */
  #failedRequests: Array<{ group?: number; start?: number }> = [];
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
  /**
   * The keys the current refresh pass re-read so far, PER GROUP. A group
   * switch must not clear another group's keys: when a re-read takes a
   * group's first page, fails on its continuation (the read moves on to the
   * next group) and the retry re-asks the continuation later, the first
   * page's rows are still covered — the group-complete filter drops only
   * rows the re-read actually replaced.
   */
  #refreshSeen = new Map<number, Set<string>>();
  readonly #fetchPage: FetchPage;

  constructor(fetchPage: FetchPage) {
    this.#fetchPage = fetchPage;
  }

  load(): void {
    this.#abort?.abort();
    this.#refreshing = false;
    this.#refreshSeen.clear();
    this.entries = [];
    this.fields = undefined;
    this.recall = false;
    this.groups = null;
    this.channels = null;
    this.readSlots = 0;
    this.totalSlots = 0;
    this.partial = false;
    this.error = null;
    this.#readGroups.clear();
    this.#pendingGroup = null;
    this.#failedRequests = [];
    this.failedGroups = [];
    this.#queue = [{}]; // the first page names the default group and the spans
    void this.#run();
  }

  retry(): void {
    if (this.status !== 'error') return;
    this.error = null;
    // The failed pages are re-asked first, then whatever was still queued.
    this.#queue = [...this.#failedRequests, ...this.#queue];
    this.#failedRequests = [];
    this.failedGroups = [];
    void this.#run();
  }

  /**
   * MOR-6204: the window closes — stop asking but keep the rows and the
   * queue. The reopen decides through `refresh()`: a paused re-read
   * continues, any other paused book re-reads from the start so pages read
   * before the close are asked again.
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
   * MOR-6204: the window REOPENED — the book is read again from the start,
   * the group the window shows first. Pages read before the close are asked
   * again: a channel stored or cleared on the radio's own front panel while
   * the window was closed must appear. The shown rows stay until each page
   * replaces them (upsert by group/channel, and a group whose re-read
   * finished drops the rows the radio no longer reports). A re-read already
   * in progress when the window closed (paused mid-refresh) simply
   * continues — it IS a from-the-start pass. A read still running under the
   * open window is left alone: no loop.
   */
  refresh(firstGroup?: number): void {
    if (this.status === 'paused' && this.#refreshing && this.#queue.length > 0) {
      this.resume();
      return;
    }
    if (this.status !== 'ready' && this.status !== 'paused') return;
    this.#abort?.abort();
    this.#abort = null;
    this.error = null;
    this.#refreshing = true;
    this.#refreshSeen.clear();
    this.#readGroups.clear();
    this.#pendingGroup = null;
    this.#failedRequests = [];
    this.failedGroups = [];
    this.readSlots = 0;
    this.#queue = [firstGroup === undefined ? {} : { group: firstGroup }];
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
    this.#failedRequests = [];
    this.failedGroups = [];
    this.#refreshing = false;
    this.#refreshSeen.clear();
    this.status = 'idle';
    this.error = null;
    this.partial = false;
    this.channels = null;
    this.groups = null;
    this.entries = [];
    this.fields = undefined;
    this.recall = false;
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
        let page: MemoryPageDto;
        try {
          page = await this.#fetchPage({ ...request, count: PAGE_SIZE }, abort.signal);
        } catch (error) {
          if (!current()) return;
          this.#queue.shift();
          // MOR-6204: a page that keeps failing never blocks the groups
          // after it — the failed request is remembered for Retry and the
          // read moves on.
          this.#failRequest(request, error instanceof Error ? error.message : String(error));
          continue;
        }
        if (!current()) return;
        if (request.group !== undefined && page.group !== request.group) {
          // MOR-6204: the server answered for ANOTHER group — this group
          // stays unread. Fail with Retry (the request is re-asked) instead
          // of ending "ready" with its slots hidden.
          this.#recordSpans(page);
          this.#queue.shift();
          this.#failRequest(request, `the page answered group ${page.group}, not group ${request.group}`);
          continue;
        }
        if (page.entries.length === 0) {
          // MOR-6204: an empty page leaves the requested slots unread —
          // fail with Retry; unread slots are never a completed read.
          this.#recordSpans(page);
          this.#queue.shift();
          this.#failRequest(request, 'the page carried no channels');
          continue;
        }
        this.#queue.shift();
        this.#acceptPage(page);
        this.#enqueueRest(page, request);
      }
      if (this.#failedRequests.length > 0) {
        // The read reached the end with failures outstanding: the failed
        // groups stay marked and Retry re-asks them.
        this.partial = this.entries.length > 0;
        this.status = 'error';
        return;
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
      let seen = this.#refreshSeen.get(page.group);
      if (seen === undefined) {
        seen = new Set();
        this.#refreshSeen.set(page.group, seen);
      }
      const byKey = new Map(this.entries.map((entry) => [`${entry.group}/${entry.channel}`, entry]));
      for (const entry of page.entries) {
        const key = `${entry.group}/${entry.channel}`;
        byKey.set(key, entry);
        seen.add(key);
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
    this.channels = page.channels;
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

  /**
   * Fails one page and moves the read on (MOR-6204): the request is
   * remembered for `retry()`, its group is marked failed for the window and
   * handled for the wrap-around (a failing page is never re-asked on its
   * own), and the groups after it are enqueued — one failing page never
   * blocks them. The queue head must already be past this request.
   */
  #failRequest(request: { group?: number; start?: number }, message: string): void {
    this.#failedRequests.push(request);
    if (request.group !== undefined) {
      this.#readGroups.add(request.group);
      if (!this.failedGroups.includes(request.group)) {
        this.failedGroups = [...this.failedGroups, request.group];
      }
      this.#enqueueNextGroup(request.group);
    }
    this.partial = this.entries.length > 0;
    this.error = message;
  }

  /** Queues what follows an accepted page. */
  #enqueueRest(page: MemoryPageDto, request: { group?: number; start?: number }): void {
    const last = page.entries.at(-1)!.channel; // the caller rejected empty pages
    if (last < page.channels.last) {
      const requestedStart = request.start ?? page.channels.first;
      if (last + 1 > requestedStart) {
        this.#queue.push({ group: page.group, start: last + 1 });
        return;
      }
      // MOR-6204: a page that does not advance past the requested start
      // would ask for itself forever — fail with Retry (the same page is
      // re-requested) instead of ending "ready" with the rest unread.
      this.#failRequest(request, 'the page did not advance');
      return;
    }
    // The group is done — also when a continuation came back empty. Move to
    // the next group exactly once; the queue never holds more than one
    // group's pages, so nothing can be enqueued twice.
    const refreshSeen = this.#refreshing ? this.#refreshSeen.get(page.group) : undefined;
    if (refreshSeen !== undefined) {
      // A re-read group replaces the old rows wholesale: channels the radio
      // no longer reports (cleared on its front panel) disappear here. A
      // group whose continuation failed keeps its first page's keys in this
      // set, so the completion after a later retry drops nothing the
      // re-read already covered.
      this.entries = this.entries.filter(
        (entry) => entry.group !== page.group || refreshSeen.has(`${entry.group}/${entry.channel}`),
      );
      this.#refreshSeen.delete(page.group);
    }
    this.#readGroups.add(page.group);
    this.#enqueueNextGroup(page.group);
  }
}

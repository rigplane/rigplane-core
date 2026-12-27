import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';
import MemoryWindow, { type MemoryWindowRadio } from '../MemoryWindow.svelte';
import MemoryFrameHarness from './MemoryFrameHarness.svelte';
import { MemoryBookController, type MemoryBookStatus } from '../../lib/runtime/memory-list.svelte';
import { MEMORY_STORAGE_KEY } from '../memory-channels';
import { setLocale } from '$lib/i18n';
import { isCommandFailureClaimed } from '$lib/stores/command-failure-claim';
import type { RadioMemoryResult, RadioStoreRequest } from '$lib/runtime/commands/panel-commands';
import type { MemoryField, MemoryPageDto } from '../../lib/types/memory-list';

const FIELDS: MemoryField[] = ['name', 'frequency', 'mode', 'toneMode', 'tone', 'duplex', 'offset'];

function pageOf(group: number, start: number, count: number, fields?: MemoryField[]): MemoryPageDto {
  const all: MemoryPageDto['entries'] = [
    {
      group, channel: 0, empty: false, status: 'stored', name: 'Pine Ridge',
      frequencyHz: 145_250_000, mode: 'FM', toneMode: 'tone', toneCentiHz: 10_000,
      duplex: 'minus', offsetHz: 600_000,
    },
    { group, channel: 1, empty: true, status: 'empty' },
    { group, channel: 2, empty: false, status: 'unreadable' },
  ];
  return {
    addressing: 'group_channel',
    group,
    groups: { first: 0, last: 1 },
    channels: { first: 0, last: 2 },
    recall: true,
    fields,
    entries: all.slice(start, start + count),
  };
}

function radioOf(overrides: Partial<MemoryWindowRadio> = {}, fields?: MemoryField[]) {
  const fetchPage = vi.fn(async (request: { group?: number; start?: number; count?: number }) =>
    pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, fields));
  return {
    name: 'IC-705',
    readable: true,
    numberSelect: null,
    book: new MemoryBookController(fetchPage),
    live: true,
    onTune: vi.fn(() => true),
    onTuneNumber: vi.fn(() => true),
    ...overrides,
  } satisfies MemoryWindowRadio;
}

const mounted: Array<() => void> = [];

function render(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(MemoryWindow, {
    target,
    props: {
      radio: radioOf(),
      local: { onTune: vi.fn(() => true) },
      onClose: vi.fn(),
      ...props,
    },
  });
  flushSync();
  mounted.push(() => { unmount(component); target.remove(); });
  return target;
}

afterEach(() => { while (mounted.length) mounted.pop()?.(); });

beforeEach(() => {
  localStorage.clear();
  // jsdom has no scrollIntoView; the row arrows call it.
  Element.prototype.scrollIntoView = vi.fn();
});

/**
 * MOR-6204: `vi.waitFor` polls on a 1 s wall clock, which the full suite
 * under load starves while the page's reply is still a few microtasks away
 * (the MOR-5212 pattern). Drive the microtask queue instead — the wait ends
 * when the read ends, not when a clock budget does.
 */
async function untilStatus(book: MemoryBookController, status: MemoryBookStatus): Promise<void> {
  for (let turn = 0; turn < 1_000 && book.status !== status; turn++) await Promise.resolve();
  flushSync();
  expect(book.status).toBe(status);
}

async function ready(book: MemoryBookController): Promise<void> {
  await untilStatus(book, 'ready');
}

describe('MemoryWindow — the radio place', () => {
  it('renders the window: title, places, group rail, rows, footer count', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);

    expect(root.querySelector('h1')?.textContent).toBe('Memory');
    expect(root.querySelector('[data-testid="mw-place-radio"]')?.textContent).toBe('In radio · IC-705');
    expect(root.querySelector('[data-testid="mw-place-local"]')?.textContent).toBe('In RigPlane');

    // Two stored channels across two groups; empty and unreadable never count.
    expect(root.querySelector('[data-testid="mw-group-all"]')?.textContent).toContain('All channels');
    expect(root.querySelector('[data-testid="mw-group-all"] small')?.textContent).toBe('2');
    expect(root.querySelector('[data-testid="mw-group-0"]')?.textContent).toContain('Group 0');
    expect(root.querySelector('[data-testid="mw-group-1"]')?.textContent).toContain('Group 1');

    const storedRow = root.querySelector('[data-testid="mw-row-radio/0/0"]');
    expect(storedRow?.textContent).toContain('Pine Ridge');
    expect(storedRow?.textContent).toContain('145.250 000');
    expect(storedRow?.textContent).toContain('FM');
    expect(storedRow?.textContent).toContain('T 100.0');
    expect(storedRow?.textContent).toContain('−600');
    // The empty slot is not listed; the unreadable one is a row without an action.
    expect(root.querySelector('[data-testid="mw-row-radio/0/1"]')).toBeNull();
    const unreadable = root.querySelector('[data-testid="mw-row-radio/0/2"]');
    expect(unreadable?.textContent).toContain('Unreadable');
    expect(unreadable?.querySelector('button')).toBeNull();

    expect(root.querySelector('[data-testid="mw-count"]')?.textContent).toBe('2 / 2');
    expect(root.querySelector('[data-testid="mw-progress"]')).toBeNull();
  });

  it('the header shows the memory channel the radio is on, and nothing outside memory mode (MOR-5861)', () => {
    const tag = { channel: 25, name: null, text: 'MEM 25', forms: ['MEM 25', 'M25'] };
    const root = render({ memoryTag: tag });
    expect(root.querySelector('.mw-header [data-testid="memory-return"]')?.textContent).toContain('MEM 25');
    expect(render().querySelector('[data-testid="memory-return"]')).toBeNull();
  });

  it('a click tunes a stored channel; the unreadable row never tunes', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-row-radio/0/0"] button') as HTMLElement).click();
    expect(radio.onTune).toHaveBeenCalledWith(0, 0);
  });

  it('the RX mark follows the observed channel, never the clicked row', async () => {
    const radio = radioOf();
    // Both groups hold a channel 0: only a group-qualified report identifies
    // the row (MOR-6204 — a group-less report marks nothing here).
    const root = render({ radio, rx: { group: 0, channel: 0 } });
    await ready(radio.book);

    const observed = root.querySelector('[data-testid="mw-row-radio/0/0"]');
    expect(observed?.classList.contains('is-observed')).toBe(true);
    expect(observed?.textContent).toContain('RX');
    // Clicking another row does not move the mark.
    (root.querySelector('[data-testid="mw-row-radio/0/0"] button') as HTMLElement).click();
    flushSync();
    expect(root.querySelectorAll('.is-observed')).toHaveLength(1);
  });

  it('searches by name across all groups and clears with the cross', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);

    const input = root.querySelector('.mw-find input') as HTMLInputElement;
    input.value = 'ridge';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-row-radio/0/2"]')).toBeNull();

    (root.querySelector('[data-testid="ui-field-clear"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-row-radio/0/2"]')).not.toBeNull();
  });

  it('filters by group from the rail and marks the count', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-group-1"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-row-radio/1/2"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-count"]')?.textContent).toBe('1 / 2');
  });

  it('an unread group or a search over a half-read book says it is still reading (MOR-6204)', async () => {
    // Group 0 arrives; group 1's page hangs, so the read never completes.
    const book = new MemoryBookController(vi.fn((request: { group?: number; start?: number; count?: number }) => {
      if (request.group === 1) return new Promise<MemoryPageDto>(() => {});
      return Promise.resolve(pageOf(0, request.start ?? 0, request.count ?? 25, FIELDS));
    }));
    const prioritize = vi.spyOn(book, 'prioritize');
    const radio = radioOf({ book });
    const root = render({ radio });
    for (let turn = 0; turn < 1_000 && book.entries.length === 0; turn++) await Promise.resolve();
    flushSync();
    expect(book.status).toBe('loading');

    // Choosing the unread group asks the book to read it first and says so.
    (root.querySelector('[data-testid="mw-group-1"]') as HTMLElement).click();
    flushSync();
    expect(prioritize).toHaveBeenCalledWith(1);
    expect(root.querySelector('[data-testid="mw-reading"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-empty"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-reading"]')?.textContent).toContain('Reading');

    // A search the half-read book cannot answer says the same.
    const input = root.querySelector('.mw-find input') as HTMLInputElement;
    input.value = 'zzz';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(root.querySelector('[data-testid="mw-reading"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-empty"]')).toBeNull();
  });

  it('a search covers every group, also with a group chosen (MOR-6204)', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-group-1"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).toBeNull(); // filtered out

    const input = root.querySelector('.mw-find input') as HTMLInputElement;
    input.value = 'pine';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull(); // found again
    expect(root.querySelector('[data-testid="mw-row-radio/1/0"]')).not.toBeNull();
  });

  it('sorts by a clicked column header and toggles the direction', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);

    const sortName = root.querySelector('[data-testid="mw-sort-name"]') as HTMLElement;
    sortName.click();
    flushSync();
    expect(sortName.getAttribute('aria-sort')).toBe('ascending');
    sortName.click();
    flushSync();
    expect(sortName.getAttribute('aria-sort')).toBe('descending');
  });

  it('shows only the columns the radio carries', async () => {
    const radio = radioOf({}, ['name', 'frequency', 'mode']);
    const root = render({ radio });
    await ready(radio.book);

    expect(root.querySelector('[data-testid="mw-sort-tone"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-sort-shift"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-sort-frequency"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-sort-group"]')).not.toBeNull();
  });

  it('a band-addressed radio (IC-9700 style) shows the group rail and column (MOR-6204)', async () => {
    const book = new MemoryBookController(
      vi.fn(async (request: { group?: number; start?: number; count?: number }) => ({
        ...pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, FIELDS),
        addressing: 'band_channel' as const,
      })),
    );
    const radio = radioOf({ book });
    const root = render({ radio });
    await ready(book);

    expect(root.querySelector('[data-testid="mw-group-0"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-group-1"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-sort-group"]')).not.toBeNull();
    // In the "All channels" list the group of each row is visible, so two
    // groups holding the same channel number stay distinguishable.
    expect(root.querySelector('[data-testid="mw-row-radio/1/0"]')?.textContent).toContain('Band 1');
    // MOR-6318: its groups are bands, and the window calls them so.
    expect(root.querySelector('.mw-rail h2')?.textContent).toBe('Bands');
    expect(root.querySelector('[data-testid="mw-sort-group"]')?.textContent?.trim()).toBe('Band');
    expect(root.textContent).not.toMatch(/\bGroups?\b/);
  });

  it('mode and tone share one tag row, so the badge cannot overlap the tone (MOR-6204)', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);

    const tags = root.querySelector('[data-testid="mw-row-radio/0/0"] .mw-tags');
    expect(tags).not.toBeNull();
    expect(tags?.textContent).toContain('FM');
    expect(tags?.textContent).toContain('T 100.0');
    expect(tags?.textContent).toContain('−600');
  });

  it('a failed page keeps the rows, marked partial, with Retry and Close', async () => {
    const radio = radioOf();
    // Fail the second group's page; the first group stays read.
    const book = new MemoryBookController(vi.fn(async (request: { group?: number; start?: number; count?: number }) => {
      if (request.group === 1) throw new Error('timeout');
      return pageOf(0, request.start ?? 0, request.count ?? 25, FIELDS);
    }));
    radio.book = book;
    const root = render({ radio });
    await untilStatus(book, 'error');

    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull(); // group 0 kept
    // Plain translated words — never the transport's raw message (MOR-6204).
    expect(root.querySelector('[data-testid="mw-error"]')?.textContent).toContain('The channels could not be read.');
    expect(root.querySelector('[data-testid="mw-error"]')?.textContent).not.toContain('timeout');
    expect(root.querySelector('[data-testid="mw-count"]')?.textContent).toContain('Partial');

    (root.querySelector('[data-testid="mw-retry"]') as HTMLElement).click();
    // retry() restarts the read synchronously (loading), then it fails again.
    await untilStatus(book, 'error'); // still failing → stays partial
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull();
  });

  it('a failed first page shows what failed with Retry and Close', async () => {
    const book = new MemoryBookController(vi.fn(async () => { throw new Error('lost'); }));
    const radio = radioOf({ book });
    const onClose = vi.fn();
    const root = render({ radio, onClose });
    await untilStatus(book, 'error');

    expect(root.querySelector('[data-testid="mw-error"]')?.textContent).toContain('The channels could not be read.');
    expect(root.querySelector('[data-testid="mw-error"]')?.textContent).not.toContain('lost');
    (root.querySelector('[data-testid="mw-error-close"]') as HTMLElement).click();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('a failed group and a search say "could not be read", never "nothing found" (MOR-6204)', async () => {
    const book = new MemoryBookController(vi.fn(async (request: { group?: number; start?: number; count?: number }) => {
      if ((request.group ?? 0) === 1) throw new Error('timeout');
      return pageOf(0, request.start ?? 0, request.count ?? 25, FIELDS);
    }));
    const radio = radioOf({ book });
    const root = render({ radio });
    await untilStatus(book, 'error');

    // Selecting the failed group says the channels could not be read — with
    // Retry — never "nothing found".
    (root.querySelector('[data-testid="mw-group-1"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-error"]')?.textContent).toContain('could not be read');
    expect(root.querySelector('[data-testid="mw-retry"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-empty"]')).toBeNull();
    expect(root.textContent).not.toContain('No matches');

    // A search the failed page cannot answer says the same.
    const input = root.querySelector('.mw-find input') as HTMLInputElement;
    input.value = 'zzz';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(root.querySelector('[data-testid="mw-error"]')?.textContent).toContain('could not be read');
    expect(root.querySelector('[data-testid="mw-empty"]')).toBeNull();
  });

  it('a group that failed mid-read says so while the groups after it still read (MOR-6204)', async () => {
    // Group 1 fails; group 2 hangs. The failed group says "could not be
    // read" while the read moves past it — never "nothing found", never a
    // wall before group 2.
    const book = new MemoryBookController(vi.fn((request: { group?: number; start?: number; count?: number }) => {
      const group = request.group ?? 0;
      if (group === 1) return Promise.reject(new Error('timeout'));
      if (group === 2) return new Promise<MemoryPageDto>(() => {});
      const page = pageOf(0, request.start ?? 0, request.count ?? 25, FIELDS);
      return Promise.resolve({ ...page, groups: { first: 0, last: 2 } });
    }));
    const radio = radioOf({ book });
    const root = render({ radio });
    for (let turn = 0; turn < 1_000 && book.failedGroups.length === 0; turn++) await Promise.resolve();
    flushSync();
    expect(book.status).toBe('loading');
    expect(book.failedGroups).toEqual([1]);

    (root.querySelector('[data-testid="mw-group-1"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-failed"]')?.textContent).toContain('could not be read');
    expect(root.querySelector('[data-testid="mw-empty"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-reading"]')).toBeNull();
  });

  it('a radio that cannot recall shows the read-only note and untunable rows', async () => {
    const book = new MemoryBookController(vi.fn(async (request: { group?: number; start?: number; count?: number }) =>
      ({ ...pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, FIELDS), recall: false })));
    const radio = radioOf({ book });
    const root = render({ radio });
    await untilStatus(book, 'ready');

    expect(root.querySelector('[data-testid="mw-readonly"]')?.textContent).toBe('Read only');
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"] button')?.hasAttribute('disabled')).toBe(true);
    // MOR-6204: the footer never says both "click to tune" and "read only".
    expect(root.querySelector('.mw-footer')?.textContent).not.toContain('Click a channel');
  });

  it('rows of a lost connection are view-only: no recall, read-only note (MOR-6204)', async () => {
    // The wiring marks the place live: false when the connection the book
    // was read on is lost — a recall could hit a station of the radio now
    // on the wire, which the kept rows no longer describe.
    const radio = radioOf({ live: false });
    const root = render({ radio });
    await ready(radio.book);

    const button = root.querySelector('[data-testid="mw-row-radio/0/0"] button') as HTMLButtonElement;
    expect(button).not.toBeNull();
    expect(button.hasAttribute('disabled')).toBe(true);
    button.click();
    expect(radio.onTune).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-readonly"]')).not.toBeNull();
    // MOR-6204: no "click to tune" next to the read-only note.
    expect(root.querySelector('.mw-footer')?.textContent).not.toContain('Click a channel');
  });

  it('a tunable book keeps the tune hint in the footer (MOR-6204)', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);
    expect(root.querySelector('.mw-footer')?.textContent).toContain('Click a channel');
    expect(root.querySelector('[data-testid="mw-readonly"]')).toBeNull();
  });

  it('a lost connection says so in plain words, also mid-read (MOR-6204)', async () => {
    // The connection can drop while the book is still being read: the window
    // must say what happened — never a silent, dead list.
    const book = new MemoryBookController(vi.fn((request: { group?: number; start?: number; count?: number }) => {
      if (request.group === 1) return new Promise<MemoryPageDto>(() => {});
      return Promise.resolve(pageOf(0, request.start ?? 0, request.count ?? 25, FIELDS));
    }));
    const radio = radioOf({ book, live: false });
    const root = render({ radio });
    for (let turn = 0; turn < 1_000 && book.entries.length === 0; turn++) await Promise.resolve();
    flushSync();
    expect(book.status).toBe('loading');

    const notice = root.querySelector('[data-testid="mw-lost"]');
    expect(notice).not.toBeNull();
    expect(notice?.textContent).toContain('connection was lost');
    expect(notice?.getAttribute('role')).toBe('status');
    // The kept rows are visibly unavailable, not just inert.
    const button = root.querySelector('[data-testid="mw-row-radio/0/0"] button') as HTMLButtonElement;
    expect(button.hasAttribute('disabled')).toBe(true);
    button.click();
    expect(radio.onTune).not.toHaveBeenCalled();
  });

  it('a live connection shows no lost-connection notice (MOR-6204)', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);
    expect(root.querySelector('[data-testid="mw-lost"]')).toBeNull();
  });

  it('a fully read book with no channels says "No channels", never "No matches" (MOR-6204)', async () => {
    // Every slot the radio reports is empty: the read completes with no rows.
    const book = new MemoryBookController(vi.fn(async () => ({
      addressing: 'group_channel' as const,
      group: 0,
      groups: { first: 0, last: 0 },
      channels: { first: 0, last: 1 },
      recall: true,
      fields: FIELDS,
      entries: [
        { group: 0, channel: 0, empty: true, status: 'empty' as const },
        { group: 0, channel: 1, empty: true, status: 'empty' as const },
      ],
    })));
    const radio = radioOf({ book });
    const root = render({ radio });
    await untilStatus(book, 'ready');

    expect(root.querySelector('[data-testid="mw-no-channels"]')?.textContent?.trim()).toBe('No channels');
    expect(root.querySelector('[data-testid="mw-empty"]')).toBeNull();

    // A search over that empty book is a search: "No matches" again.
    const input = root.querySelector('.mw-find input') as HTMLInputElement;
    input.value = 'zzz';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(root.querySelector('[data-testid="mw-no-channels"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-empty"]')?.textContent).toBe('No matches');
  });

  it('a radio identity change under the open window resets the place, group filter and search (MOR-6204)', async () => {
    const first = radioOf();
    const props = proxy({ radio: first, local: { onTune: vi.fn(() => true) }, onClose: vi.fn() });
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(MemoryWindow, { target, props });
    flushSync();
    mounted.push(() => { unmount(component); target.remove(); });
    await ready(first.book);

    // Choose a group and type a search: both belong to the old radio.
    (target.querySelector('[data-testid="mw-group-1"]') as HTMLElement).click();
    const input = target.querySelector('.mw-find input') as HTMLInputElement;
    input.value = 'pine';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(target.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull(); // search spans groups

    // A reconnect to another radio of the same layout rebuilds the place.
    const second = radioOf({ name: 'IC-705' }); // same model and layout, new authority
    props.radio = { ...second, name: 'IC-7100' };
    flushSync();
    await ready(second.book);

    // The stale filter is gone: the whole new book shows, unfiltered.
    expect(target.querySelector('.mw-find input') as HTMLInputElement).toHaveProperty('value', '');
    expect(target.querySelector('[data-testid="mw-group-all"]')?.classList.contains('is-chosen')).toBe(true);
    expect(target.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull();
    expect(target.querySelector('[data-testid="mw-row-radio/1/0"]')).not.toBeNull();
  });

  it('a reopen reads the ready book again in the background, keeping the rows (MOR-6204)', async () => {
    // Channels changed on the radio's front panel must appear on reopen:
    // the window refreshes a fully read book instead of serving it forever.
    const fetchPage = vi.fn(async (request: { group?: number; start?: number; count?: number }) =>
      pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, FIELDS));
    const book = new MemoryBookController(fetchPage);
    book.load();
    await untilStatus(book, 'ready');
    const callsBefore = fetchPage.mock.calls.length;

    const radio = radioOf({ book });
    const root = render({ radio });
    // The background re-read starts, and the shown rows never blank.
    expect(book.status).toBe('loading');
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull();
    await untilStatus(book, 'ready');
    expect(fetchPage.mock.calls.length).toBeGreaterThan(callsBefore);
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull();
  });

  it('a reopen while the read is paused re-reads the book from the start (MOR-6204)', async () => {
    // The window closed mid-read; a channel stored while it was closed sits
    // on a page the first read already asked. The reopen must re-ask that
    // page — a plain resume would serve the stale copy forever (this is the
    // journey "RECALL in the dialog puts the radio on the listed channel").
    const stored = new Map<string, string>([['0/0', 'Pine Ridge']]);
    let gate: Promise<void> | null = null;
    let openGate: (() => void) | undefined;
    const fetchPage = vi.fn(async (request: { group?: number; start?: number; count?: number }): Promise<MemoryPageDto> => {
      if (gate && request.start !== undefined) await gate;
      const group = request.group ?? 0;
      const start = request.start ?? 0;
      const count = request.count ?? 25;
      const entries: MemoryPageDto['entries'] = [];
      for (let channel = start; channel <= Math.min(start + count - 1, 30); channel += 1) {
        const name = stored.get(`${group}/${channel}`);
        entries.push(name === undefined
          ? { group, channel, empty: true, status: 'empty' as const }
          : { group, channel, empty: false, status: 'stored' as const, name, frequencyHz: 145_250_000, mode: 'FM' });
      }
      return {
        addressing: 'group_channel' as const, group,
        groups: { first: 0, last: 0 }, channels: { first: 0, last: 30 },
        recall: true, fields: FIELDS, entries,
      };
    });
    const book = new MemoryBookController(fetchPage);
    gate = new Promise<void>((resolve) => { openGate = resolve; });
    book.load();
    // The first page is in; the read stops on the gated continuation, and
    // the window closes there.
    for (let turn = 0; turn < 1_000 && fetchPage.mock.calls.length < 2; turn++) await Promise.resolve();
    book.pause();
    expect(book.status).toBe('paused');

    // Stored while the window was closed — on the page the first read
    // already asked.
    stored.set('0/5', 'Stored While Closed');
    openGate!();

    const root = render({ radio: radioOf({ book }) });
    // The reopen re-reads, and the rows the first read had never blank.
    expect(book.status).toBe('loading');
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull();
    await untilStatus(book, 'ready');
    // The channel stored while closed is listed.
    expect(root.querySelector('[data-testid="mw-row-radio/0/5"]')?.textContent).toContain('Stored While Closed');
    // The book was re-asked from the very first page, not resumed.
    expect(fetchPage.mock.calls.slice(2).map(([request]) => request.start)).toEqual([undefined, 25]);
  });

  it('a read finishing under an open window does not read again (MOR-6204)', async () => {
    const fetchPage = vi.fn(async (request: { group?: number; start?: number; count?: number }) =>
      pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, FIELDS));
    const book = new MemoryBookController(fetchPage);
    const radio = radioOf({ book });
    render({ radio });
    await untilStatus(book, 'ready');
    // The first read finished while the window was open: no refresh loop.
    const callsAfterRead = fetchPage.mock.calls.length;
    for (let turn = 0; turn < 20; turn += 1) { await Promise.resolve(); flushSync(); }
    expect(fetchPage.mock.calls.length).toBe(callsAfterRead);
    expect(book.status).toBe('ready');
  });

  it('closing the window pauses the read and keeps the rows (MOR-6204)', async () => {
    const radio = radioOf();
    const onClose = vi.fn();
    const root = render({ radio, onClose });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-close"]') as HTMLElement).click();
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(radio.book.status).toBe('ready'); // a finished read stays finished
    expect(radio.book.entries).toHaveLength(6); // the rows survive the close
  });

  it('Escape closes the window, and clears a non-empty search first', async () => {
    const radio = radioOf();
    const onClose = vi.fn();
    const root = render({ radio, onClose });
    await ready(radio.book);

    const section = root.querySelector('[data-testid="memory-window"]') as HTMLElement;
    const input = root.querySelector('.mw-find input') as HTMLInputElement;
    input.value = 'pine';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    flushSync();
    expect(onClose).not.toHaveBeenCalled(); // the field claimed Esc and cleared itself

    section.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('clicking the title, the footer or an unreadable row keeps typing and the arrows working (MOR-6204)', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);

    const section = root.querySelector('[data-testid="memory-window"]') as HTMLElement;
    const input = root.querySelector('.mw-find input') as HTMLInputElement;

    const deadSpots = [
      'h1', // the title
      '.mw-footer', // the footer
      '[data-testid="mw-row-radio/0/2"]', // the unreadable row
    ];
    for (const [iteration, selector] of deadSpots.entries()) {
      // Query each time: earlier steps re-render the rows.
      (root.querySelector(selector) as HTMLElement).click();
      flushSync();
      // The click lands on no control: the window root takes the keyboard.
      expect(document.activeElement, `dead spot ${iteration + 1}`).toBe(section);

      // The arrows walk the rows.
      section.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true, cancelable: true }));
      flushSync();
      expect(document.activeElement).toBe(root.querySelector('[data-mw-row]'));
      (document.activeElement as HTMLElement).blur();

      // Typing goes to the search.
      section.dispatchEvent(new KeyboardEvent('keydown', { key: 'x', bubbles: true, cancelable: true }));
      flushSync();
      expect(document.activeElement).toBe(input);
      expect(input.value).toBe('x');
      input.value = '';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
    }
  });

  it('Esc with text in the search clears it first wherever the focus is; the next Esc closes (MOR-6204)', async () => {
    const radio = radioOf();
    const onClose = vi.fn();
    const root = render({ radio, onClose });
    await ready(radio.book);

    const section = root.querySelector('[data-testid="memory-window"]') as HTMLElement;
    const input = root.querySelector('.mw-find input') as HTMLInputElement;
    input.value = 'pine';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    // Move the focus off the field (a dead-spot click lands on the root).
    (root.querySelector('h1') as HTMLElement).click();
    flushSync();
    expect(document.activeElement).toBe(section);

    section.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    flushSync();
    expect(onClose).not.toHaveBeenCalled();
    expect(input.value).toBe('');

    section.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('Retry removes itself and the keyboard stays with the window (MOR-6204)', async () => {
    const book = new MemoryBookController(vi.fn(async (request: { group?: number; start?: number; count?: number }) => {
      if ((request.group ?? 0) === 1) throw new Error('timeout');
      return pageOf(0, request.start ?? 0, request.count ?? 25, FIELDS);
    }));
    const radio = radioOf({ book });
    const root = render({ radio });
    await untilStatus(book, 'error');

    const section = root.querySelector('[data-testid="memory-window"]') as HTMLElement;
    const retry = root.querySelector('[data-testid="mw-retry"]') as HTMLElement;
    retry.click();
    flushSync();
    // The button is gone with the error state; focus did not fall to <body>.
    expect(root.querySelector('[data-testid="mw-retry"]')).not.toBe(retry);
    expect(document.activeElement).toBe(section);
    section.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true, cancelable: true }));
    flushSync();
    expect(document.activeElement).toBe(root.querySelector('[data-mw-row]'));
  });
});

describe('MemoryWindow — the RigPlane place', () => {
  it('lists the browser catalogue and tunes a channel locally', async () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
      2: { freq: 14_275_000, mode: 'USB', name: 'Breakfast' },
    }));
    const local = { onTune: vi.fn(() => true) };
    const radio = radioOf();
    const root = render({ radio, local });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-place-local"]') as HTMLElement).click();
    flushSync();

    const row = root.querySelector('[data-testid="mw-row-local/1"]');
    expect(row?.textContent).toContain('River Club');
    expect(row?.textContent).toContain('146.520 000');
    // The local catalogue has no groups: no rail, no group column.
    expect(root.querySelector('.mw-rail')).toBeNull();
    expect(root.querySelector('[data-testid="mw-sort-group"]')).toBeNull();

    (row?.querySelector('button') as HTMLElement).click();
    expect(local.onTune).toHaveBeenCalledWith(146_520_000, 'FM');
  });

  it('marks the local row the observed VFO reports', async () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const root = render({ radio: null, vfo: { frequencyHz: 146_520_000, mode: 'FM' } });
    flushSync();

    // No radio features at all: the place label stands alone, no tabs.
    expect(root.querySelector('[data-testid="mw-place-radio"]')).toBeNull();
    expect(root.querySelector('.mw-place-label')?.textContent).toBe('In RigPlane');
    expect(root.querySelector('[data-testid="mw-row-local/1"]')?.classList.contains('is-observed')).toBe(true);
  });

  it('an empty local catalogue says "No channels", never "No matches" (MOR-6204)', () => {
    const root = render({ radio: null });
    flushSync();
    expect(root.querySelector('[data-testid="mw-no-channels"]')?.textContent).toContain('No channels');
    expect(root.querySelector('[data-testid="mw-empty"]')).toBeNull();
  });
});

describe('MemoryWindow — save, rename, delete in the RigPlane place (MOR-6204)', () => {
  function storedChannels(): Record<string, { freq: number; mode: string; name: string }> {
    return JSON.parse(localStorage.getItem(MEMORY_STORAGE_KEY) ?? '{}');
  }

  function typeName(root: HTMLElement, name: string): void {
    const input = root.querySelector('.mw-name-dialog input') as HTMLInputElement;
    input.value = name;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
  }

  /** Type a name into the open "Edit channel" dialog and save it. */
  async function editName(root: HTMLElement, name: string): Promise<void> {
    const input = root.querySelector('[data-testid="memory-edit"] input') as HTMLInputElement;
    input.value = name;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    (root.querySelector('[data-testid="me-save"]') as HTMLElement).click();
    for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
    flushSync();
  }

  it('saves the current frequency and mode at the lowest free number', () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      2: { freq: 14_275_000, mode: 'USB', name: 'Breakfast' },
    }));
    const root = render({ radio: null, vfo: { frequencyHz: 145_500_000, mode: 'FM' } });

    (root.querySelector('[data-testid="mw-save"]') as HTMLElement).click();
    flushSync();
    const dialog = root.querySelector('[data-testid="ui-dialog-panel"]');
    expect(dialog).not.toBeNull();
    // The dialog sits inside the window's font host: the Memory window's UI
    // font reaches it even though it lives outside the window section.
    expect(root.querySelector('.mw-dialog-host [data-testid="ui-dialog-panel"]')).not.toBeNull();
    expect(dialog?.querySelector('h1')?.textContent).toBe('Save frequency');
    // The stored frequency/mode sit beside the title; no number/group controls.
    expect(dialog?.textContent).toContain('145.500 000');
    expect(dialog?.textContent).toContain('FM');
    expect(dialog?.querySelector('select')).toBeNull();

    typeName(root, 'Simplex');
    (root.querySelector('[data-testid="mw-name-save"]') as HTMLElement).click();
    flushSync();

    // Channel 2 was taken: the new entry takes the lowest free number, 1.
    expect(storedChannels()['1']).toEqual({ freq: 145_500_000, mode: 'FM', name: 'Simplex' });
    expect(storedChannels()['2']).toEqual({ freq: 14_275_000, mode: 'USB', name: 'Breakfast' });
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull(); // closed
    expect(root.querySelector('[data-testid="mw-row-local/1"]')?.textContent).toContain('Simplex');
  });

  it('says why Save does nothing when the radio stops reporting while the dialog is open', () => {
    const props = proxy({
      radio: null, local: { onTune: vi.fn(() => true) }, onClose: vi.fn(),
      vfo: { frequencyHz: 145_500_000, mode: 'FM' } as { frequencyHz: number; mode: string } | null,
    });
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(MemoryWindow, { target, props });
    flushSync();
    mounted.push(() => { unmount(component); target.remove(); });
    (target.querySelector('[data-testid="mw-empty-save"]') as HTMLElement).click();
    flushSync();
    props.vfo = null;
    flushSync();
    (target.querySelector('[data-testid="mw-name-save"]') as HTMLElement).click();
    flushSync();
    expect(target.querySelector('[data-testid="mw-name-error"]')?.textContent)
      .toBe('The radio has not reported its frequency yet.');
    expect(storedChannels()).toEqual({});
    props.vfo = { frequencyHz: 7_100_000, mode: 'LSB' };
    flushSync();
    (target.querySelector('[data-testid="mw-name-save"]') as HTMLElement).click();
    flushSync();
    expect(storedChannels()[1]).toMatchObject({ freq: 7_100_000, mode: 'LSB' });
  });

  it('an unnamed save takes the frequency as the name, never a blank', () => {
    const root = render({ radio: null, vfo: { frequencyHz: 145_500_000, mode: 'FM' } });
    // An empty list offers the ONE save button in the centre (MOR-6204).
    (root.querySelector('[data-testid="mw-empty-save"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-name-save"]') as HTMLElement).click();
    flushSync();
    expect(storedChannels()['1']).toEqual({ freq: 145_500_000, mode: 'FM', name: '145.500 000' });
  });

  it('Cancel and Esc close the dialog without saving — and never close the window', () => {
    const onClose = vi.fn();
    const root = render({ radio: null, vfo: { frequencyHz: 145_500_000, mode: 'FM' }, onClose });

    (root.querySelector('[data-testid="mw-empty-save"]') as HTMLElement).click();
    flushSync();
    typeName(root, 'Not stored');
    (root.querySelector('[data-testid="mw-name-cancel"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
    expect(storedChannels()).toEqual({});

    (root.querySelector('[data-testid="mw-empty-save"]') as HTMLElement).click();
    flushSync();
    const input = root.querySelector('.mw-name-dialog input') as HTMLInputElement;
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    flushSync();
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
    expect(onClose).not.toHaveBeenCalled(); // the WINDOW stayed open
    expect(storedChannels()).toEqual({});
  });

  it('is disabled with the reason visible when the frequency is unknown', () => {
    // A stored channel: the ONE save button is the toolbar one (MOR-6204).
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const root = render({ radio: null }); // no vfo: the radio has not reported it
    const button = root.querySelector('[data-testid="mw-save"]') as HTMLButtonElement;
    expect(button.getAttribute('aria-disabled')).toBe('true');
    expect(button.title).toContain('has not reported its frequency');
    button.click();
    flushSync();
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
  });

  it('is disabled when the reported mode is UNKNOWN — a mode stand-in, not a mode (MOR-6204)', () => {
    // The backend reports the mode UNKNOWN for an unassigned status code:
    // like a missing mode it must never be stored as the channel's mode.
    const root = render({ radio: null, vfo: { frequencyHz: 145_500_000, mode: 'UNKNOWN' } });
    const button = root.querySelector('[data-testid="mw-empty-save"]') as HTMLButtonElement;
    expect(button.getAttribute('aria-disabled')).toBe('true');
    expect(button.title).toContain('has not reported its frequency');
    button.click();
    flushSync();
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
    expect(storedChannels()).toEqual({});
  });

  it("a save merges onto the list as it is NOW — a second tab's entries survive (MOR-6204)", () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      2: { freq: 14_275_000, mode: 'USB', name: 'Breakfast' },
    }));
    const root = render({ radio: null, vfo: { frequencyHz: 145_500_000, mode: 'FM' } });

    // A second browser tab writes the shared key AFTER this window mounted.
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      2: { freq: 14_275_000, mode: 'USB', name: 'Breakfast' },
      3: { freq: 433_500_000, mode: 'FM', name: 'Other Tab' },
    }));

    (root.querySelector('[data-testid="mw-save"]') as HTMLElement).click();
    flushSync();
    typeName(root, 'Simplex');
    (root.querySelector('[data-testid="mw-name-save"]') as HTMLElement).click();
    flushSync();

    // The other tab's channel 3 is not erased; the save takes channel 1,
    // and the window shows the merged list.
    const stored = storedChannels();
    expect(stored['1']).toEqual({ freq: 145_500_000, mode: 'FM', name: 'Simplex' });
    expect(stored['2']).toEqual({ freq: 14_275_000, mode: 'USB', name: 'Breakfast' });
    expect(stored['3']).toEqual({ freq: 433_500_000, mode: 'FM', name: 'Other Tab' });
    expect(root.querySelector('[data-testid="mw-row-local/3"]')?.textContent).toContain('Other Tab');
  });

  it('edit, delete and undo merge onto the list as it is NOW (MOR-6204)', async () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const root = render({ radio: null, vfo: { frequencyHz: 146_520_000, mode: 'FM' } });

    // A second tab adds a channel after this window mounted.
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
      2: { freq: 433_500_000, mode: 'FM', name: 'Other Tab' },
    }));

    // Edit keeps the other tab's channel.
    (root.querySelector('[data-testid="mw-edit-local/1"]') as HTMLElement).click();
    flushSync();
    await editName(root, 'Tuesday Net');
    expect(storedChannels()['1']).toEqual({ freq: 146_520_000, mode: 'FM', name: 'Tuesday Net' });
    expect(storedChannels()['2']).toEqual({ freq: 433_500_000, mode: 'FM', name: 'Other Tab' });

    // Delete keeps it too — and undo restores onto the fresh list.
    (root.querySelector('[data-testid="mw-delete-local/1"]') as HTMLElement).click();
    flushSync();
    expect(storedChannels()['1']).toBeUndefined();
    expect(storedChannels()['2']).toEqual({ freq: 433_500_000, mode: 'FM', name: 'Other Tab' });
    (root.querySelector('[data-testid="mw-undo-delete"]') as HTMLElement).click();
    flushSync();
    expect(storedChannels()['1']).toEqual({ freq: 146_520_000, mode: 'FM', name: 'Tuesday Net' });
    expect(storedChannels()['2']).toEqual({ freq: 433_500_000, mode: 'FM', name: 'Other Tab' });
  });

  it('is disabled with the reason visible when the list is full', () => {
    const full: Record<string, { freq: number; mode: string; name: string }> = {};
    for (let channel = 1; channel <= 99; channel += 1) {
      full[String(channel)] = { freq: 145_000_000 + channel * 1_000, mode: 'FM', name: `Ch ${channel}` };
    }
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify(full));
    const root = render({ radio: null, vfo: { frequencyHz: 145_500_000, mode: 'FM' } });
    const button = root.querySelector('[data-testid="mw-save"]') as HTMLButtonElement;
    expect(button.getAttribute('aria-disabled')).toBe('true');
    expect(button.title).toContain('full');
    button.click();
    flushSync();
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
  });

  it('an empty local place is one short line and the save button — no explanation block', () => {
    const root = render({ radio: null, vfo: { frequencyHz: 145_500_000, mode: 'FM' } });
    const empty = root.querySelector('[data-testid="mw-no-channels"]');
    expect(empty?.textContent).toContain('No channels');
    // Exactly ONE save button: the centre one while the list is empty — the
    // toolbar never shows a second identical button (MOR-6204).
    expect(root.querySelector('[data-testid="mw-save"]')).toBeNull();
    const button = empty?.querySelector('[data-testid="mw-empty-save"]') as HTMLButtonElement;
    expect(button.getAttribute('aria-disabled')).toBeNull();
    // The empty-state button opens the same save dialog.
    button.click();
    flushSync();
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).not.toBeNull();
  });

  it('a non-empty local list keeps the ONE save button in the toolbar (MOR-6204)', () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const root = render({ radio: null, vfo: { frequencyHz: 145_500_000, mode: 'FM' } });
    expect(root.querySelector('[data-testid="mw-save"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-empty-save"]')).toBeNull();
    // After a delete empties the list the centre button takes over again.
    (root.querySelector('[data-testid="mw-delete-local/1"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-save"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-empty-save"]')).not.toBeNull();
  });

  it('the header reserves the row actions’ space, so the columns stay aligned (MOR-6204)', async () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const radio = radioOf();
    const root = render({ radio, vfo: { frequencyHz: 145_500_000, mode: 'FM' } });
    await ready(radio.book);

    // The radio place has no row actions: no reserved space in the header.
    expect(root.querySelector('[data-testid="mw-head-space"]')).toBeNull();

    (root.querySelector('[data-testid="mw-place-local"]') as HTMLElement).click();
    flushSync();
    // The local place's rows carry actions — the header keeps their width.
    expect(root.querySelector('[data-testid="mw-head-space"]')).not.toBeNull();
    expect(root.querySelector('.mw-head')?.classList.contains('has-actions')).toBe(true);
  });

  it('edits a channel in the "Edit channel" dialog and takes the edit back with one click', async () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const root = render({
      radio: null, vfo: { frequencyHz: 146_520_000, mode: 'FM' },
      local: { onTune: vi.fn(() => true), modes: ['FM', 'USB'] },
    });
    const edit = root.querySelector('[data-testid="mw-edit-local/1"]') as HTMLElement;
    expect(edit.getAttribute('aria-label')).toBe('Edit');
    edit.click();
    flushSync();
    const input = root.querySelector('[data-testid="memory-edit"] input') as HTMLInputElement;
    expect(input.value).toBe('River Club');
    const mode = root.querySelector('[data-testid="me-mode"]') as HTMLSelectElement;
    expect([...mode.options].map((option) => option.value)).toEqual(['FM', 'USB']);
    mode.value = 'USB';
    mode.dispatchEvent(new Event('change', { bubbles: true }));
    await editName(root, 'Tuesday Net');

    expect(storedChannels()['1']).toEqual({ freq: 146_520_000, mode: 'USB', name: 'Tuesday Net' });
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-row-local/1"]')?.textContent).toContain('Tuesday Net');
    expect(root.querySelector('[data-testid="mw-edited"]')?.textContent).toContain('Changed: 01.');

    (root.querySelector('[data-testid="mw-undo-edit"]') as HTMLElement).click();
    for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
    flushSync();
    expect(storedChannels()['1']).toEqual({ freq: 146_520_000, mode: 'FM', name: 'River Club' });
    expect(root.querySelector('[data-testid="mw-edited"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toBe('The old channel is back: 01.');
  });

  it('a failed edit-undo keeps its offer and says why', async () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const root = render({
      radio: null, vfo: { frequencyHz: 146_520_000, mode: 'FM' },
      local: { onTune: vi.fn(() => true), modes: ['FM', 'USB'] },
    });
    (root.querySelector('[data-testid="mw-edit-local/1"]') as HTMLElement).click();
    flushSync();
    await editName(root, 'Tuesday Net');

    // Another tab changes the channel before the Undo.
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'Other Tab' },
    }));
    window.dispatchEvent(new StorageEvent('storage', { key: MEMORY_STORAGE_KEY }));
    flushSync();

    (root.querySelector('[data-testid="mw-undo-edit"]') as HTMLElement).click();
    for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
    flushSync();
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toContain('changed since it was read');
    expect(storedChannels()['1']).toEqual({ freq: 146_520_000, mode: 'FM', name: 'Other Tab' });
    // The offer stays: another try or a fresh edit can still take it back.
    expect(root.querySelector('[data-testid="mw-undo-edit"]')).not.toBeNull();
  });

  it('local undo offers show only on the RigPlane tab', async () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const radio = radioOf();
    const root = render({
      radio, vfo: { frequencyHz: 146_520_000, mode: 'FM' },
      local: { onTune: vi.fn(() => true), modes: ['FM', 'USB'] },
    });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-place-local"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-edit-local/1"]') as HTMLElement).click();
    flushSync();
    await editName(root, 'Tuesday Net');
    expect(root.querySelector('[data-testid="mw-undo-edit"]')).not.toBeNull();

    (root.querySelector('[data-testid="mw-place-radio"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-edited"]')).toBeNull();

    (root.querySelector('[data-testid="mw-place-local"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-undo-edit"]')).not.toBeNull();

    // The delete undo behaves the same way.
    (root.querySelector('[data-testid="mw-delete-local/1"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-undo-delete"]')).not.toBeNull();
    (root.querySelector('[data-testid="mw-place-radio"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-undo"]')).toBeNull();
    (root.querySelector('[data-testid="mw-place-local"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-undo-delete"]')).not.toBeNull();
  });

  it('Undo keeps the keyboard with the window', async () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const root = render({
      radio: null, vfo: { frequencyHz: 146_520_000, mode: 'FM' },
      local: { onTune: vi.fn(() => true), modes: ['FM', 'USB'] },
    });
    const section = root.querySelector('[data-testid="memory-window"]') as HTMLElement;

    (root.querySelector('[data-testid="mw-edit-local/1"]') as HTMLElement).click();
    flushSync();
    await editName(root, 'Tuesday Net');
    const undoEdit = root.querySelector('[data-testid="mw-undo-edit"]') as HTMLElement;
    undoEdit.focus();
    undoEdit.click();
    for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
    flushSync();
    expect(root.querySelector('[data-testid="mw-edited"]')).toBeNull();
    expect(document.activeElement).toBe(section);

    (root.querySelector('[data-testid="mw-delete-local/1"]') as HTMLElement).click();
    flushSync();
    const undoDelete = root.querySelector('[data-testid="mw-undo-delete"]') as HTMLElement;
    undoDelete.focus();
    undoDelete.click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-undo"]')).toBeNull();
    expect(document.activeElement).toBe(section);
  });

  it('deletes with no confirmation and takes it back with one click', () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
      2: { freq: 14_275_000, mode: 'USB', name: 'Breakfast' },
    }));
    const root = render({ radio: null, vfo: { frequencyHz: 146_520_000, mode: 'FM' } });

    // One click deletes — no confirmation dialog appears.
    (root.querySelector('[data-testid="mw-delete-local/1"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-row-local/1"]')).toBeNull();
    expect(storedChannels()['1']).toBeUndefined();
    expect(storedChannels()['2']).toBeDefined();

    // The footer offers the undo; one click restores the same number.
    expect(root.querySelector('[data-testid="mw-undo"]')?.textContent).toContain('Deleted: River Club');
    (root.querySelector('[data-testid="mw-undo-delete"]') as HTMLElement).click();
    flushSync();
    expect(storedChannels()['1']).toEqual({ freq: 146_520_000, mode: 'FM', name: 'River Club' });
    expect(root.querySelector('[data-testid="mw-row-local/1"]')?.textContent).toContain('River Club');
    expect(root.querySelector('[data-testid="mw-undo"]')).toBeNull();
  });

  it('typing in the name field never tunes a channel and never reaches the search', () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({
      1: { freq: 146_520_000, mode: 'FM', name: 'River Club' },
    }));
    const local = { onTune: vi.fn(() => true) };
    const root = render({ radio: null, local, vfo: { frequencyHz: 145_500_000, mode: 'FM' } });

    (root.querySelector('[data-testid="mw-save"]') as HTMLElement).click();
    flushSync();
    const input = root.querySelector('.mw-name-dialog input') as HTMLInputElement;
    input.value = 'x';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'x', bubbles: true, cancelable: true }));
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    flushSync();

    expect(local.onTune).not.toHaveBeenCalled(); // Enter confirmed, never tuned
    expect((root.querySelector('.mw-find input') as HTMLInputElement).value).toBe(''); // no search leak
    expect(storedChannels()['2']).toEqual({ freq: 145_500_000, mode: 'FM', name: 'x' });
  });

  it('the radio place has no row actions: its channels are the radio\'s own', async () => {
    const radio = radioOf();
    const root = render({ radio });
    await ready(radio.book);
    expect(root.querySelector('[data-testid^="mw-edit-"]')).toBeNull();
    expect(root.querySelector('[data-testid^="mw-delete-"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-save"]')).toBeNull();
  });
});

describe('MemoryWindow — the RigPlane list shared by browser tabs (MOR-6318)', () => {
  const VFO = { frequencyHz: 14_074_000, mode: 'USB' };
  const entry = (name: string, freq = 7_074_000) => ({ freq, mode: 'LSB', name });

  /** Another tab writes the list; `announce` delivers the browser's event. */
  function otherTab(list: Record<string, unknown>, announce = true): void {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify(list));
    if (announce) window.dispatchEvent(new StorageEvent('storage', { key: MEMORY_STORAGE_KEY }));
    flushSync();
  }
  const stored = () => JSON.parse(localStorage.getItem(MEMORY_STORAGE_KEY) ?? '{}');
  const click = (root: HTMLElement, testid: string) => {
    (root.querySelector(`[data-testid="${testid}"]`) as HTMLElement).click();
    flushSync();
  };
  const notice = (root: HTMLElement) =>
    root.querySelector('[data-testid="mw-write-notice"]')?.textContent?.trim();
  const full = () => Object.fromEntries(Array.from({ length: 99 }, (_, i) => [i + 1, entry(`CH${i + 1}`)]));

  it('shows the other tab\'s change at once and turns Save off when the list fills up', () => {
    otherTab({ 1: entry('One') }, false);
    const root = render({ radio: null, vfo: VFO });
    expect(root.querySelector('[data-testid="mw-save"]')?.getAttribute('aria-disabled')).toBeNull();
    otherTab(full());
    expect(root.querySelector('[data-testid="mw-row-local/99"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-save"]')?.getAttribute('aria-disabled')).toBe('true');
  });

  it('never deletes or edits a different channel that took the number', async () => {
    otherTab({ 1: entry('One') }, false);
    const root = render({ radio: null, vfo: VFO });
    otherTab({ 1: entry('Other', 3_573_000) }, false);
    click(root, 'mw-delete-local/1');
    expect(stored()[1].name).toBe('Other');
    expect(notice(root)).toContain('changed in another tab');
    expect(root.querySelector('[data-testid="mw-row-local/1"]')?.textContent).toContain('Other');

    click(root, 'mw-edit-local/1');
    otherTab({ 1: entry('Third', 1_840_000) });
    const input = root.querySelector('[data-testid="memory-edit"] input') as HTMLInputElement;
    input.value = 'Mine';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    click(root, 'me-save');
    for (let turn = 0; turn < 20; turn += 1) await Promise.resolve();
    flushSync();
    expect(stored()[1].name).toBe('Third');
    expect(root.querySelector('[data-testid="me-message"]')?.textContent).toContain('Nothing was changed');
  });

  it('says so when another tab filled the list while the name was typed', () => {
    otherTab({ 1: entry('One') }, false);
    const root = render({ radio: null, vfo: VFO });
    click(root, 'mw-save');
    otherTab(full());
    click(root, 'mw-name-save');
    expect(root.querySelector('[data-testid="mw-name-error"]')?.textContent)
      .toBe('The list is full — delete a channel first.');
  });

  it('says so when the browser refuses to save, and changes nothing', () => {
    otherTab({ 1: entry('One') }, false);
    const root = render({ radio: null, vfo: VFO });
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const refuse = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new DOMException('full', 'QuotaExceededError');
    });
    try {
      click(root, 'mw-delete-local/1');
      expect(notice(root)).toBe('The browser did not save the list. Nothing was changed.');
      expect(root.querySelector('[data-testid="mw-row-local/1"]')).not.toBeNull();
      click(root, 'mw-save');
      click(root, 'mw-name-save');
      expect(root.querySelector('[data-testid="mw-name-error"]')?.textContent)
        .toBe('The browser did not save the list. Nothing was changed.');
      expect(root.querySelectorAll('[data-testid^="mw-row-local/"]')).toHaveLength(1);
    } finally {
      refuse.mockRestore();
      warn.mockRestore();
    }
  });

  it('a damaged entry is skipped, never offered as free and never overwritten', () => {
    const damaged = { 1: null, 3: { freq: 'x', mode: 'FM', name: 'Bad' }, note: 7 };
    otherTab({ ...damaged, 2: entry('Two') }, false);
    const root = render({ radio: null, vfo: VFO });
    expect(root.querySelectorAll('[data-testid^="mw-row-local/"]')).toHaveLength(1);

    click(root, 'mw-save');
    click(root, 'mw-name-save');
    expect(stored()).toMatchObject({ ...damaged, 2: entry('Two'), 4: { freq: 14_074_000, mode: 'USB' } });
    click(root, 'mw-delete-local/2');
    expect(stored()).toMatchObject(damaged);
    expect(stored()[2]).toBeUndefined();
  });

  it('Undo into a list that filled up says why and stays offered', () => {
    otherTab(full(), false);
    const root = render({ radio: null, vfo: VFO });
    click(root, 'mw-delete-local/5');
    otherTab(full());
    click(root, 'mw-undo-delete');
    expect(notice(root)).toBe('The list is full — delete a channel first.');
    expect(root.querySelector('[data-testid="mw-undo-delete"]')).not.toBeNull();
  });
});

describe('MemoryWindow — the name dialog stacked on the window frame (MOR-6204)', () => {
  // The wiring mounts the Memory window INSIDE its own dialog frame
  // (FrequencyEntryDialog), and the name dialog sits on top of both. These
  // tests mount the two dialogs together: the TOPMOST one must own Tab and
  // Escape — Esc closes only the name dialog, and Tab cycles only its
  // controls plus the global force-off UNKEY.
  function renderFramed(props: Record<string, unknown> = {}) {
    const target = document.createElement('div');
    document.body.appendChild(target);
    const onClose = vi.fn();
    const onFrameClose = vi.fn();
    const component = mount(MemoryFrameHarness, {
      target,
      props: {
        radio: null,
        local: { onTune: vi.fn(() => true) },
        vfo: { frequencyHz: 145_500_000, mode: 'FM' },
        onClose,
        onFrameClose,
        ...props,
      },
    });
    flushSync();
    mounted.push(() => { unmount(component); target.remove(); });
    return { target, onClose, onFrameClose };
  }

  function mountUnkey(): HTMLElement {
    const unkey = document.createElement('button');
    unkey.setAttribute('data-tx-force-off', '');
    unkey.textContent = 'UNKEY';
    document.body.appendChild(unkey);
    mounted.push(() => { unkey.remove(); });
    return unkey;
  }

  async function openNameDialog(target: HTMLElement): Promise<HTMLElement> {
    (target.querySelector('[data-testid="mw-empty-save"]') as HTMLElement).click();
    flushSync();
    await Promise.resolve(); // the dialog's initial-focus microtask
    const dialog = target.querySelector('[data-testid="ui-dialog-panel"]') as HTMLElement;
    expect(dialog).not.toBeNull();
    return dialog;
  }

  it('Esc belongs to the name dialog: a filled field clears first, then only the name dialog closes', async () => {
    const { target, onClose, onFrameClose } = renderFramed();
    await Promise.resolve();
    await openNameDialog(target);

    const input = target.querySelector('.mw-name-dialog input') as HTMLInputElement;
    input.value = 'Tuesday Net';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    // Keys typed in the name field never reach a window-level radio shortcut.
    const shortcut = vi.fn();
    window.addEventListener('keydown', shortcut);
    try {
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'x', bubbles: true, cancelable: true }));
      expect(shortcut).not.toHaveBeenCalled();

      // Esc with text clears the field first (as elsewhere) — nothing closes.
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
      flushSync();
      expect(input.value).toBe('');
      expect(target.querySelector('[data-testid="ui-dialog-panel"]')).not.toBeNull();
      expect(onClose).not.toHaveBeenCalled();
      expect(onFrameClose).not.toHaveBeenCalled();

      // The next Esc closes ONLY the name dialog; the window stays open.
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
      flushSync();
      expect(target.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
      expect(target.querySelector('[data-testid="memory-window"]')).not.toBeNull();
      expect(onClose).not.toHaveBeenCalled();
      expect(onFrameClose).not.toHaveBeenCalled();
      expect(shortcut).not.toHaveBeenCalled();

      // With the name dialog gone the window's frame owns Esc again.
      await Promise.resolve(); // the focus-restore microtask
      const opener = target.querySelector('[data-testid="mw-empty-save"]') as HTMLElement;
      opener.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
      expect(onFrameClose).toHaveBeenCalledTimes(1);
      expect(shortcut).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener('keydown', shortcut);
    }
  });

  it('Tab cycles the name dialog plus the global UNKEY — never the covered window (MOR-6204 SAFETY)', async () => {
    const unkey = mountUnkey();
    const { target } = renderFramed();
    await Promise.resolve();
    const dialog = await openNameDialog(target);

    // Tab from the last control steps OUT — onto exactly the force-off
    // UNKEY, the one allowed step outside the topmost dialog.
    const save = target.querySelector('[data-testid="mw-name-save"]') as HTMLElement;
    save.focus();
    save.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
    expect(document.activeElement).toBe(unkey);

    // Tab on the UNKEY steps back into the name dialog's own cycle.
    unkey.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
    expect(dialog.contains(document.activeElement)).toBe(true);

    // Shift+Tab from the first control reaches the UNKEY backwards — never
    // a control of the covered window behind the dialog.
    const first = dialog.querySelector('[data-testid="ui-dialog-close"]') as HTMLElement;
    first.focus();
    first.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true }));
    expect(document.activeElement).toBe(unkey);

    // Enter and Space on the UNKEY keep working: never cancelled, never
    // closing a dialog, never leaking to the layout shortcuts.
    const shortcut = vi.fn();
    window.addEventListener('keydown', shortcut);
    try {
      for (const key of ['Enter', ' ']) {
        const press = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });
        unkey.dispatchEvent(press);
        expect(press.defaultPrevented).toBe(false);
        expect(shortcut).not.toHaveBeenCalled();
      }
    } finally {
      window.removeEventListener('keydown', shortcut);
    }
    expect(target.querySelector('[data-testid="ui-dialog-panel"]')).not.toBeNull();
    expect(target.querySelector('[data-testid="memory-window"]')).not.toBeNull();
  });
});

describe('MemoryWindow — the number grid', () => {
  it('offers a number grid with the explanation behind "?" when the radio cannot be read', () => {
    const radio = radioOf({ readable: false, numberSelect: { first: 1, last: 99 } });
    const root = render({ radio });

    expect(root.querySelector('[data-testid="mw-place-radio"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-slot-1"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="mw-slot-99"]')).not.toBeNull();
    (root.querySelector('[data-testid="mw-slot-5"]') as HTMLElement).click();
    expect(radio.onTuneNumber).toHaveBeenCalledWith(5);

    const tooltip = root.querySelector('[data-testid="mw-why-tooltip"]') as HTMLElement;
    expect(tooltip.classList.contains('is-open')).toBe(false);
    (root.querySelector('[data-testid="mw-why"]') as HTMLElement).click();
    flushSync();
    expect(tooltip.classList.contains('is-open')).toBe(true);
    expect(tooltip.textContent).toContain('tune by number');
  });

  it('a lost connection disables the number grid and says so (MOR-6204)', () => {
    const radio = radioOf({ readable: false, numberSelect: { first: 1, last: 99 }, live: false });
    const root = render({ radio });

    expect(root.querySelector('[data-testid="mw-lost"]')?.textContent).toContain('connection was lost');
    const slot = root.querySelector('[data-testid="mw-slot-5"]') as HTMLButtonElement;
    expect(slot.hasAttribute('disabled')).toBe(true);
    slot.click();
    expect(radio.onTuneNumber).not.toHaveBeenCalled();
  });

  it('disables Recall, Store and Clear with a tooltip until the active receiver is known', () => {
    const radio = radioOf({
      readable: false, numberSelect: { first: 1, last: 99 },
      canStore: true, canClear: true, onStore: vi.fn(), onClear: vi.fn(),
    });
    const radioActions = proxy({
      blockedReason: 'core.memory.window.receiverUnknown' as string | null,
      reading: null as { frequencyHz: number; mode: string } | null,
    });
    const root = render({ radio, radioActions });
    const reason = 'Waiting for the radio to report which receiver is active.';
    for (const id of ['mw-slot-5', 'mw-store', 'mw-clear-open']) {
      const button = root.querySelector<HTMLButtonElement>(`[data-testid="${id}"]`)!;
      expect(button.getAttribute('aria-disabled')).toBe('true');
      expect(button.title).toBe(reason);
      button.click();
    }
    expect(root.textContent).not.toContain(reason);
    expect(root.querySelector('[data-testid="mw-store-go"], [data-testid="mw-clear-go"]')).toBeNull();
    expect(radio.onTuneNumber).not.toHaveBeenCalled();

    radioActions.blockedReason = null;
    radioActions.reading = { frequencyHz: 7_100_000, mode: 'LSB' };
    flushSync();
    const slot = root.querySelector<HTMLButtonElement>('[data-testid="mw-slot-5"]')!;
    expect(slot.getAttribute('aria-disabled')).toBeNull();
    slot.click();
    expect(radio.onTuneNumber).toHaveBeenCalledWith(5);
    const store = root.querySelector<HTMLButtonElement>('[data-testid="mw-store"]')!;
    expect(store.getAttribute('aria-disabled')).toBeNull();
    store.click();
    flushSync();
    expect(root.textContent).toContain('7.100 000 LSB');
  });
});

describe('MemoryWindow — MOR-6205 store into the radio / clear a channel', () => {
  const VFO = { frequencyHz: 145_250_000, mode: 'FM' };

  function storeResult(channel: number, group = 0) {
    return {
      outcome: 'stored' as const,
      group,
      channel,
      entry: {
        group, channel, empty: false, status: 'stored' as const,
        name: 'Pine Ridge', frequencyHz: 145_250_000, mode: 'FM',
      },
      frequencyHz: 145_250_000,
      mode: 'FM',
      message: null,
    };
  }

  function writeRadio(overrides: Partial<MemoryWindowRadio> = {}) {
    return radioOf({
      canStore: true,
      canClear: true,
      onStore: vi.fn(async () => storeResult(1)),
      onClear: vi.fn(async () => ({
        outcome: 'cleared' as const,
        group: 0,
        channel: 0,
        entry: { group: 0, channel: 0, empty: true, status: 'empty' as const },
        frequencyHz: null,
        mode: null,
        message: null,
      })),
      ...overrides,
    });
  }

  /** Pump microtasks until the stubbed write settles and the notice renders. */
  async function settle(): Promise<void> {
    for (let turn = 0; turn < 50; turn += 1) await Promise.resolve();
    flushSync();
  }

  function channelSelect(root: HTMLElement, testid: string): HTMLSelectElement {
    const select = root.querySelector(`[data-testid="${testid}"]`);
    expect(select).not.toBeNull();
    return select as HTMLSelectElement;
  }

  function choose(select: HTMLSelectElement, value: string): void {
    select.value = value;
    select.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
  }

  it('offers no Store or Clear button on a radio without the write (FTX-1)', async () => {
    const radio = radioOf();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    expect(root.querySelector('[data-testid="mw-store"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-clear-open"]')).toBeNull();
    expect(root.querySelector('[data-testid^="mw-clear-radio/"]')).toBeNull();
  });

  it('a radio that can Store but not Clear keeps the row Clear buttons disabled with the reason', async () => {
    const onClear = vi.fn();
    const radio = radioOf({
      canStore: true,
      canClear: false,
      onStore: vi.fn(async () => storeResult(1)),
      onClear,
    });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    const reason = 'Not available on this radio yet';
    // Stored and unreadable rows alike keep their trash button in place.
    for (const key of ['mw-clear-radio/0/0', 'mw-clear-radio/0/2']) {
      const button = root.querySelector(`[data-testid="${key}"]`) as HTMLButtonElement;
      expect(button).not.toBeNull();
      expect(button.getAttribute('aria-disabled')).toBe('true');
      expect(button.title).toBe(reason);
      button.click();
      flushSync();
    }
    expect(onClear).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-clear-ask"]')).toBeNull();
    expect(root.querySelector('[data-testid="ui-dialog-panel"]')).toBeNull();
  });

  it('a number-grid radio that can Store but not Clear keeps Clear disabled with the reason', () => {
    const onClear = vi.fn();
    const radio = radioOf({
      readable: false,
      numberSelect: { first: 1, last: 3 },
      canStore: true,
      canClear: false,
      onStore: vi.fn(async () => ({
        outcome: 'sent' as const, group: null, channel: 2,
        entry: null, frequencyHz: 145_250_000, mode: 'FM', message: null,
      })),
      onClear,
    });
    const root = render({ radio, vfo: VFO });

    const button = root.querySelector('[data-testid="mw-clear-open"]') as HTMLButtonElement;
    expect(button).not.toBeNull();
    expect(button.getAttribute('aria-disabled')).toBe('true');
    expect(button.title).toBe('Not available on this radio yet');
    button.click();
    flushSync();
    expect(onClear).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-clear-ask"]')).toBeNull();
  });

  it('a lost connection keeps priority over the Clear-unavailable reason', async () => {
    const radio = radioOf({
      canStore: true,
      canClear: false,
      onStore: vi.fn(async () => storeResult(1)),
      onClear: vi.fn(),
      live: false,
    });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    const button = root.querySelector('[data-testid="mw-clear-radio/0/0"]') as HTMLButtonElement;
    expect(button).not.toBeNull();
    expect(button.getAttribute('aria-disabled')).toBe('true');
    expect(button.title).toContain('connection was lost');
    expect(button.title).not.toContain('Not available on this radio yet');
  });

  it('the Store picker never offers a stored or unreadable slot as free, and suggests an empty one', async () => {
    const radio = writeRadio();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    const select = channelSelect(root, 'mw-store-channel');
    const labels = [...select.options].map((option) => option.text);
    expect(labels).toEqual(['00 · Pine Ridge', '01 · Empty', '02 · Unreadable']);
    for (const label of labels) expect(label.toLowerCase()).not.toContain('free');
    // The suggestion is the genuinely empty channel.
    expect(select.value).toBe('1');
  });

  it('stores into an empty channel without a question and reports the read-back', async () => {
    const radio = writeRadio();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(radio.onStore).toHaveBeenCalledExactlyOnceWith({
      group: 0, channel: 1, frequencyHz: 145_250_000, mode: 'FM',
    });
    // No overwrite question for the empty channel.
    expect(root.querySelector('[data-testid="mw-store-ask"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toContain('Stored in Group 0 · 01.');
  });

  it('storing into a stored channel asks once, naming what is there', async () => {
    const radio = writeRadio();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '0');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    flushSync();

    // The question — not a send.
    expect(radio.onStore).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-store-ask"]')?.textContent).toContain('Pine Ridge');
    // The one question answered: the write goes out.
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    expect(radio.onStore).toHaveBeenCalledExactlyOnceWith({
      group: 0, channel: 0, frequencyHz: 145_250_000, mode: 'FM',
    });
  });

  it('the unreadable question says its content cannot be read', async () => {
    const radio = writeRadio();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '2');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    flushSync();

    expect(radio.onStore).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-store-ask"]')?.textContent).toContain('cannot report');
  });

  it('an unreadable row carries the same Clear button but never tunes', async () => {
    const onClear = vi.fn(async () => ({
      outcome: 'cleared' as const,
      group: 0,
      channel: 2,
      entry: null,
      frequencyHz: null,
      mode: null,
      message: null,
    }));
    const radio = writeRadio({ onClear });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    const row = root.querySelector('[data-testid="mw-row-radio/0/2"]');
    expect(row?.textContent).toContain('Unreadable');
    // The same trash button in the same actions column as the stored rows …
    const clear = root.querySelector('[data-testid="mw-clear-radio/0/2"]') as HTMLElement;
    expect(clear).not.toBeNull();
    expect(clear.closest('.mw-actions')).not.toBeNull();
    // … but no tune face: the row never tunes.
    expect(row?.querySelector('[data-mw-row]')).toBeNull();
    (row as HTMLElement).click();
    flushSync();
    expect(radio.onTune).not.toHaveBeenCalled();

    clear.click();
    flushSync();
    // The unreadable question says its content cannot be read — not a send.
    expect(root.querySelector('[data-testid="mw-clear-ask"]')?.textContent).toContain('cannot report');
    expect(onClear).not.toHaveBeenCalled();
    (root.querySelector('[data-testid="mw-clear-go"]') as HTMLElement).click();
    await settle();

    expect(onClear).toHaveBeenCalledExactlyOnceWith({ group: 0, channel: 2 });
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toContain('Cleared Group 0 · 02.');
  });

  it('an unnamed stored channel names its frequency and mode once', async () => {
    // A stored channel with no name: the overwrite question must not fill
    // the missing name with the frequency and print it again.
    const fetchPage = vi.fn(async (): Promise<MemoryPageDto> => ({
      addressing: 'group_channel',
      group: 0,
      groups: { first: 0, last: 0 },
      channels: { first: 0, last: 1 },
      recall: true,
      fields: FIELDS,
      entries: [
        { group: 0, channel: 0, empty: false, status: 'stored', frequencyHz: 145_250_000, mode: 'FM' },
        { group: 0, channel: 1, empty: true, status: 'empty' },
      ],
    }));
    const radio = writeRadio({ book: new MemoryBookController(fetchPage) });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '0');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    flushSync();

    const ask = root.querySelector('[data-testid="mw-store-ask"]')?.textContent ?? '';
    expect(ask).toContain('145.250 000');
    expect(ask).toContain('FM');
    // Once — not as the name and again as the frequency.
    expect(ask.split('145.250 000')).toHaveLength(2);
  });

  it('every Store/Clear dialog carries its own Cancel and Close', async () => {
    const radio = writeRadio();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-store-cancel"]')).not.toBeNull();
    expect(root.querySelector('[data-testid="ui-dialog-close"]')).not.toBeNull();
    (root.querySelector('[data-testid="mw-store-cancel"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-store-channel"]')).toBeNull();

    (root.querySelector('[data-testid="mw-clear-radio/0/0"]') as HTMLElement).click();
    flushSync();
    expect(root.querySelector('[data-testid="mw-clear-ask"]')?.textContent).toContain('Pine Ridge');
    expect(root.querySelector('[data-testid="mw-clear-cancel"]')).not.toBeNull();
    (root.querySelector('[data-testid="mw-clear-cancel"]') as HTMLElement).click();
    flushSync();
    expect(radio.onClear).not.toHaveBeenCalled();
  });

  it('clears a listed channel after one question and drops its row', async () => {
    const radio = writeRadio();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-clear-radio/0/0"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-clear-go"]') as HTMLElement).click();
    await settle();

    expect(radio.onClear).toHaveBeenCalledExactlyOnceWith({ group: 0, channel: 0 });
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toContain('Cleared Group 0 · 00.');
  });

  it('the number grid lists bare numbers and probes the unknown channel', async () => {
    const onStore = vi.fn(async () => ({
      outcome: 'sent' as const, group: null, channel: 2,
      entry: null, frequencyHz: 145_250_000, mode: 'FM', message: null,
    }));
    const probe = vi.fn(async () => (
      { group: 0, channel: 2, empty: true, status: 'empty' } as const
    ));
    const radio = radioOf({
      readable: false, numberSelect: { first: 1, last: 3 }, canStore: true, onStore, onProbeSlot: probe,
    });
    const root = render({ radio, vfo: VFO });

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    const select = channelSelect(root, 'mw-store-channel');
    expect([...select.options].map((option) => option.text)).toEqual(['01', '02', '03']);
    choose(select, '2');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    // The probe read the channel first; empty writes without a question.
    expect(probe).toHaveBeenCalledExactlyOnceWith(null, 2);
    expect(root.querySelector('[data-testid="mw-store-ask"]')).toBeNull();
    expect(onStore).toHaveBeenCalledExactlyOnceWith({
      group: null, channel: 2, frequencyHz: 145_250_000, mode: 'FM',
      previousEntry: { group: 0, channel: 2, empty: true, status: 'empty' },
    });
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toContain('Sent to 02.');
  });

  it('a number-grid store reports the read-back but leaves the book alone', async () => {
    const onStore = vi.fn(async () => ({
      outcome: 'stored' as const,
      group: null,
      channel: 2,
      entry: {
        group: 0, channel: 2, empty: false, status: 'stored' as const,
        frequencyHz: 145_250_000, mode: 'FM',
      },
      frequencyHz: 145_250_000,
      mode: 'FM',
      message: null,
    }));
    const probe = vi.fn(async () => (
      { group: 0, channel: 2, empty: true, status: 'empty' } as const
    ));
    const radio = radioOf({
      readable: false, numberSelect: { first: 1, last: 3 }, canStore: true, onStore, onProbeSlot: probe,
    });
    const root = render({ radio, vfo: VFO });

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '2');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    // The empty probe answer writes without a question, and the read-back
    // names the stored slot — but the grid never gains a row: the entry
    // stays out of the unread book.
    expect(root.querySelector('[data-testid="mw-store-ask"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toContain('Stored in 02.');
    expect(radio.book.entries).toHaveLength(0);
  });

  it('a number-grid store reports a read-back that disagrees', async () => {
    const onStore = vi.fn(async () => ({
      outcome: 'mismatch' as const,
      group: null,
      channel: 2,
      entry: {
        group: 0, channel: 2, empty: false, status: 'stored' as const,
        frequencyHz: 7_100_000, mode: 'LSB',
      },
      frequencyHz: 145_250_000,
      mode: 'FM',
      message: null,
    }));
    const probe = vi.fn(async () => (
      { group: 0, channel: 2, empty: true, status: 'empty' } as const
    ));
    const radio = radioOf({
      readable: false, numberSelect: { first: 1, last: 3 }, canStore: true, onStore, onProbeSlot: probe,
    });
    const root = render({ radio, vfo: VFO });

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '2');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toContain('not what was sent');
    expect(radio.book.entries).toHaveLength(0);
  });

  it('a number-grid clear reports the read-back but leaves the book alone', async () => {
    const onClear = vi.fn(async () => ({
      outcome: 'cleared' as const,
      group: null,
      channel: 2,
      entry: { group: 0, channel: 2, empty: true, status: 'empty' as const },
      frequencyHz: null,
      mode: null,
      message: null,
    }));
    const radio = radioOf({
      readable: false, numberSelect: { first: 1, last: 3 }, canClear: true, onClear,
    });
    const root = render({ radio, vfo: VFO });

    (root.querySelector('[data-testid="mw-clear-open"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-clear-channel'), '2');
    (root.querySelector('[data-testid="mw-clear-go"]') as HTMLElement).click();
    await settle();

    expect(onClear).toHaveBeenCalledExactlyOnceWith({ group: null, channel: 2 });
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent).toContain('Cleared 02.');
    expect(radio.book.entries).toHaveLength(0);
  });

  it('an occupied number-grid channel asks before anything is written', async () => {
    const onStore = vi.fn(async () => ({
      outcome: 'sent' as const, group: null, channel: 2,
      entry: null, frequencyHz: 145_250_000, mode: 'FM', message: null,
    }));
    const probe = vi.fn(async () => ({
      group: 0, channel: 2, empty: false, status: 'stored' as const,
      name: 'Pine Ridge', frequencyHz: 145_250_000, mode: 'FM',
    }));
    const radio = radioOf({
      readable: false, numberSelect: { first: 1, last: 3 }, canStore: true, onStore, onProbeSlot: probe,
    });
    const root = render({ radio, vfo: VFO });

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '2');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    // The question — not a send.
    expect(onStore).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-store-ask"]')?.textContent).toContain('Pine Ridge');
    // The one question answered: the write goes out.
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    expect(onStore).toHaveBeenCalledExactlyOnceWith({
      group: null, channel: 2, frequencyHz: 145_250_000, mode: 'FM',
      previousEntry: await probe.mock.results[0].value,
    });
  });

  it('a failed probe asks the honest cannot-tell question', async () => {
    const onStore = vi.fn(async () => ({
      outcome: 'sent' as const, group: null, channel: 2,
      entry: null, frequencyHz: 145_250_000, mode: 'FM', message: null,
    }));
    const probe = vi.fn(async (): Promise<null> => {
      throw new Error('fetchMemoryPage: 404');
    });
    const radio = radioOf({
      readable: false, numberSelect: { first: 1, last: 3 }, canStore: true, onStore, onProbeSlot: probe,
    });
    const root = render({ radio, vfo: VFO });

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '2');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(onStore).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-store-ask"]')?.textContent)
      .toContain('cannot tell whether this channel is in use');
    // The honest question answered: the write goes out.
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    expect(onStore).toHaveBeenCalledExactlyOnceWith({
      group: null, channel: 2, frequencyHz: 145_250_000, mode: 'FM',
    });
  });

  it('nothing is written while the probe runs, and the Store press sends once', async () => {
    const onStore = vi.fn(async () => ({
      outcome: 'sent' as const, group: null, channel: 2,
      entry: null, frequencyHz: 145_250_000, mode: 'FM', message: null,
    }));
    let resolveProbe!: (entry: { group: 0; channel: 2; empty: true; status: 'empty' }) => void;
    const probe = vi.fn(() => new Promise<{ group: 0; channel: 2; empty: true; status: 'empty' }>(
      (resolve) => { resolveProbe = resolve; },
    ));
    const radio = radioOf({
      readable: false, numberSelect: { first: 1, last: 3 }, canStore: true, onStore, onProbeSlot: probe,
    });
    const root = render({ radio, vfo: VFO });

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '2');
    const go = root.querySelector('[data-testid="mw-store-go"]') as HTMLButtonElement;
    go.click();
    flushSync();
    // While the read runs the button is held and a second press sends nothing.
    expect(go.getAttribute('aria-disabled')).toBe('true');
    go.click();
    flushSync();
    expect(probe).toHaveBeenCalledTimes(1);
    expect(onStore).not.toHaveBeenCalled();
    resolveProbe({ group: 0, channel: 2, empty: true, status: 'empty' });
    await settle();
    // The empty probe answer writes once, without a question.
    expect(root.querySelector('[data-testid="mw-store-ask"]')).toBeNull();
    expect(onStore).toHaveBeenCalledTimes(1);
  });

  it('sends and asks nothing when the radio dropped while the probe ran (MOR-6318)', async () => {
    let answer!: (entry: null) => void;
    const onStore = vi.fn(async () => storeResult(1));
    const radio = writeRadio({
      onStore, onProbeSlot: () => new Promise<null>((resolve) => { answer = resolve; }),
    });
    const props = proxy({ radio, vfo: VFO, local: { onTune: vi.fn() }, onClose: vi.fn() });
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(MemoryWindow, { target, props });
    mounted.push(() => { unmount(component); target.remove(); });
    flushSync();
    await ready(radio.book);
    (target.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    (target.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    props.radio = { ...radio, live: false };
    flushSync();
    answer(null);
    await settle();
    expect(onStore).not.toHaveBeenCalled();
    expect(target.querySelector('[data-testid="mw-store-ask"]')).toBeNull();
    expect(target.querySelector('[data-testid="mw-write-notice"]')?.textContent)
      .toBe('The connection was lost — the list is view only.');
  });

  it('an unread group on a readable radio is probed before the write', async () => {
    // Group 1's page never arrives: the book knows group 0 and the spans,
    // but group 1 stays unread — the slot the dialog names for it.
    const groupOnePending = vi.fn(async (request: { group?: number; start?: number; count?: number }) => {
      if (request.group === 1) return new Promise<MemoryPageDto>(() => {});
      return pageOf(request.group ?? 0, request.start ?? 0, request.count ?? 25, FIELDS);
    });
    const probe = vi.fn(async () => ({
      group: 1, channel: 0, empty: false, status: 'stored' as const,
      name: 'Group One', frequencyHz: 145_250_000, mode: 'FM',
    }));
    const radio = writeRadio({
      book: new MemoryBookController(groupOnePending), onProbeSlot: probe,
    });
    const root = render({ radio, vfo: VFO });
    for (let turn = 0; turn < 1_000 && radio.book.entries.length < 3; turn++) {
      await Promise.resolve();
    }
    flushSync();
    expect(radio.book.entries).toHaveLength(3);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-group'), '1');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(probe).toHaveBeenCalledExactlyOnceWith(1, 0);
    expect(radio.onStore).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-store-ask"]')?.textContent).toContain('Group One');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    expect(radio.onStore).toHaveBeenCalledExactlyOnceWith({
      group: 1, channel: 0, frequencyHz: 145_250_000, mode: 'FM',
      previousEntry: await probe.mock.results[0].value,
    });
  });

  /** Store into the suggested free channel and return the notice. */
  async function storeNotice(result: Record<string, unknown>, props: Record<string, unknown> = {}): Promise<string> {
    const radio = writeRadio({
      onStore: async () => ({
        outcome: 'refused', group: 0, channel: 1, entry: null,
        frequencyHz: 145_250_000, mode: 'FM', message: null, ...result,
      }),
    });
    const root = render({ radio, vfo: VFO, ...props });
    await ready(radio.book);
    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    return root.querySelector('[data-testid="mw-write-notice"]')?.textContent?.trim() ?? '';
  }

  it.each([
    ['radio_nak', 'The radio did not store this.'],
    ['unsupported_command', 'RigPlane cannot do this on this radio. Nothing was sent.'],
    ['command_failed', 'Storing into Group 0 · 01 did not work. Check the channel, then try again.'],
    ['a_code_from_a_newer_server', 'Storing into Group 0 · 01 did not work. Check the channel, then try again.'],
    [undefined, 'The radio is not ready. Check Group 0 · 01, then try again in a moment.'],
  ])('words the refusal %s plainly and keeps the raw text in the log (MOR-6318)', async (errorCode, expected) => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const notice = await storeNotice({ errorCode, message: 'radio health is degraded' });
    const logged = warn.mock.calls.flat().join(' ');
    warn.mockRestore();
    expect(notice).toBe(expected);
    expect(logged).toContain('radio health is degraded');
  });

  it('says a refusal in the chosen language (MOR-6318)', async () => {
    await setLocale('ru-RU');
    try {
      expect(await storeNotice({ errorCode: 'radio_nak', message: 'Radio rejected memory write' }))
        .toBe('Радио не сохранило это.');
    } finally {
      await setLocale('en-US');
    }
  });

  it('keeps the wording of a refusal the command layer already translated', async () => {
    const stale = "The radio's frequency or mode changed — open Store again.";
    expect(await storeNotice({ message: stale })).toBe(stale);
  });

  it('does not blame memory mode after Core itself switched the radio to the VFO (MOR-6318)', async () => {
    const vfoLast = { lastCommandedSource: 'vfo' };
    expect(await storeNotice({ errorCode: 'memory_store_refused_restored' }, vfoLast))
      .toBe('The radio did not store this.');
    expect(await storeNotice({ errorCode: 'memory_store_refused_left_on_target' }, vfoLast))
      .toBe('The radio did not store this. The radio was left on channel Group 0 · 01.');
  });

  it('claims the failure of its own pending write until the window closes (MOR-6318)', async () => {
    const failure = (params: Record<string, unknown>, code = 'radio_nak', name = 'memory_write') =>
      isCommandFailureClaimed({ name, params, code });
    const own = { group: 0, channel: 1 };
    const radio = writeRadio({ onStore: () => new Promise<never>(() => {}) });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);
    expect(failure(own)).toBe(false);
    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    expect(failure(own)).toBe(true);
    expect(failure({ group: 0, channel: 2 })).toBe(false);
    expect(failure(own, 'radio_nak', 'memory_clear')).toBe(false);
    mounted.pop()?.();
    expect(failure(own)).toBe(false);
  });

  it('after "no answer in time" only the late timeout stays claimed (MOR-6318)', async () => {
    await storeNotice({ outcome: 'timed-out', confirmation: new Promise<never>(() => {}) });
    const claimed = (code: string) =>
      isCommandFailureClaimed({ name: 'memory_write', params: { group: 0, channel: 1 }, code });
    expect(claimed('command_timeout')).toBe(true);
    expect(claimed('radio_nak')).toBe(false);
  });

  it('after a refused Store the next dialog opens on the same group and channel (MOR-6205)', async () => {
    const outcomes = ['refused', 'stored'] as const;
    let attempt = 0;
    const onStore = vi.fn(async ({ group, channel }: { group: number | null; channel: number }) => ({
      ...storeResult(channel, group ?? 0), outcome: outcomes[attempt++], entry: null, errorCode: 'radio_nak',
    }));
    const radio = writeRadio({ onStore });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);
    const press = async (testid: string) => {
      (root.querySelector(`[data-testid="${testid}"]`) as HTMLElement).click();
      flushSync();
      await settle();
    };
    const chosen = () => [
      channelSelect(root, 'mw-store-group').value, channelSelect(root, 'mw-store-channel').value,
    ];
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    await press('mw-store');
    choose(channelSelect(root, 'mw-store-group'), '1');
    choose(channelSelect(root, 'mw-store-channel'), '2'); // unreadable: asks once
    await press('mw-store-go');
    await press('mw-store-go');
    expect(onStore).toHaveBeenLastCalledWith(expect.objectContaining({ group: 1, channel: 2 }));

    await press('mw-store');
    expect(chosen()).toEqual(['1', '2']);
    await press('mw-store-go');
    await press('mw-store-go');
    warn.mockRestore();
    // It landed this time: the dialog suggests a free channel again.
    await press('mw-store');
    expect(chosen()).toEqual(['0', '1']);
  });

  it('a refused write is shown, not silent', async () => {
    const onStore = vi.fn(async () => ({
      outcome: 'refused' as const, group: 0, channel: 1,
      entry: null, frequencyHz: 145_250_000, mode: 'FM',
      message: 'the radio refused the write',
    }));
    const radio = writeRadio({ onStore });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent)
      .toContain('The radio is not ready.');
  });

  it.each([
    ['mw-store', 'mw-store-go', 'Group 0 · 01 was stored.', 'stored'],
    ['mw-clear-radio/0/0', 'mw-clear-go', 'Group 0 · 00 was cleared.', 'cleared'],
  ] as const)('shows an unknown result and then confirmation from %s', async (open, go, text, outcome) => {
    let confirm!: () => void;
    const timedOut = async ({ group, channel }: { group: number | null; channel: number }) => {
      const facts = { group, channel, entry: null, frequencyHz: null, mode: null, message: null };
      return {
        ...facts, outcome: 'timed-out' as const,
        confirmation: new Promise<typeof facts & { outcome: typeof outcome }>(
          (resolve) => { confirm = () => resolve({ ...facts, outcome }); },
        ),
      };
    };
    const radio = writeRadio({ onStore: timedOut, onClear: timedOut });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector(`[data-testid="${open}"]`) as HTMLElement).click();
    flushSync();
    (root.querySelector(`[data-testid="${go}"]`) as HTMLElement).click();
    await settle();

    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent?.trim()).toBe(
      `The radio did not answer in time. It is not known whether ${text}`,
    );
    expect(root.querySelector('[data-testid="mw-row-radio/0/0"]')).not.toBeNull();
    confirm();
    await settle();
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent?.trim()).toBe(
      outcome === 'stored' ? 'Stored in Group 0 · 01.' : 'Cleared Group 0 · 00.',
    );
  });

  it('reports the slot read-back without claiming a timed-out Store succeeded', async () => {
    const onStore = async ({ group, channel, frequencyHz, mode }: RadioStoreRequest): Promise<RadioMemoryResult> => {
      const facts = { group, channel, frequencyHz, mode, message: null, outcome: 'timed-out' as const };
      return {
        ...facts, entry: null, confirmation: Promise.resolve({
          ...facts, entry: { group: group ?? 0, channel, frequencyHz, mode, empty: false },
        }),
      };
    };
    const radio = writeRadio({ onStore });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent)
      .toContain('The Store could not be confirmed.');
    expect(root.querySelector('[data-testid="mw-row-radio/0/1"]')).not.toBeNull();
  });

  it.each([
    ['memory_store_refused_restored', ''],
    ['memory_store_refused', ''],
    ['memory_store_refused_left_on_target', ' The radio was left on channel Group 0 · 01.'],
  ])('shows the Store recovery message for %s', async (errorCode, suffix) => {
    const radio = writeRadio({
      onStore: async () => ({
        outcome: 'refused', group: 0, channel: 1, entry: null,
        frequencyHz: 145_250_000, mode: 'FM', message: 'Rejected memory write', errorCode,
      }),
    });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);
    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    expect(root.querySelector('[data-testid="mw-write-notice"]')?.textContent?.trim()).toBe(
      'The radio is in memory mode and did not store this. Switch it to VFO, then store again.' + suffix,
    );
  });

  it('reads the channel on every Store press: a stale empty row still asks when the probe finds it occupied', async () => {
    // The book says channel 1 is empty (a read-back may have timed out after
    // the radio stored it): the probe wins over the stale row.
    const probe = vi.fn(async () => ({
      group: 0, channel: 1, empty: false, status: 'stored' as const,
      name: 'Late Arrival', frequencyHz: 145_250_000, mode: 'FM',
    }));
    const radio = writeRadio({ onProbeSlot: probe });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '1');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(probe).toHaveBeenCalledExactlyOnceWith(0, 1);
    expect(radio.onStore).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-store-ask"]')?.textContent).toContain('Late Arrival');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    expect(radio.onStore).toHaveBeenCalledExactlyOnceWith({
      group: 0, channel: 1, frequencyHz: 145_250_000, mode: 'FM',
      previousEntry: await probe.mock.results[0].value,
    });
  });

  it('an empty probe answer writes at once even when the book says the slot is stored', async () => {
    // The book says channel 0 holds Pine Ridge (cleared on the radio since):
    // the probe wins over the stale row — no question.
    const probe = vi.fn(async () => ({ group: 0, channel: 0, empty: true, status: 'empty' as const }));
    const radio = writeRadio({ onProbeSlot: probe });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '0');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(probe).toHaveBeenCalledExactlyOnceWith(0, 0);
    expect(root.querySelector('[data-testid="mw-store-ask"]')).toBeNull();
    expect(radio.onStore).toHaveBeenCalledExactlyOnceWith({
      group: 0, channel: 0, frequencyHz: 145_250_000, mode: 'FM',
      previousEntry: { group: 0, channel: 0, empty: true, status: 'empty' },
    });
  });

  it('a failed probe over an empty book row asks the cannot-tell question instead of writing', async () => {
    const probe = vi.fn(async (): Promise<null> => {
      throw new Error('fetchMemoryPage: 504');
    });
    const radio = writeRadio({ onProbeSlot: probe });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '1');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(probe).toHaveBeenCalledExactlyOnceWith(0, 1);
    expect(radio.onStore).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-store-ask"]')?.textContent)
      .toContain('cannot tell whether this channel is in use');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();
    expect(radio.onStore).toHaveBeenCalledExactlyOnceWith({
      group: 0, channel: 1, frequencyHz: 145_250_000, mode: 'FM',
    });
  });

  it('a failed probe asks with what the book knows when it knows the slot', async () => {
    const probe = vi.fn(async (): Promise<null> => {
      throw new Error('fetchMemoryPage: 504');
    });
    const radio = writeRadio({ onProbeSlot: probe });
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '0');
    (root.querySelector('[data-testid="mw-store-go"]') as HTMLElement).click();
    await settle();

    expect(probe).toHaveBeenCalledExactlyOnceWith(0, 0);
    expect(radio.onStore).not.toHaveBeenCalled();
    expect(root.querySelector('[data-testid="mw-store-ask"]')?.textContent).toContain('Pine Ridge');
  });

  it('the overwrite question takes focus to Cancel, so Enter alone cannot accept it', async () => {
    const radio = writeRadio();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    choose(channelSelect(root, 'mw-store-channel'), '0');
    // The operator held Enter on Store: focus sits on the Store button.
    const go = root.querySelector('[data-testid="mw-store-go"]') as HTMLElement;
    go.focus();
    go.click();
    await settle();

    expect(root.querySelector('[data-testid="mw-store-ask"]')).not.toBeNull();
    expect(document.activeElement).toBe(root.querySelector('[data-testid="mw-store-cancel"]'));
  });

  it('the Clear question opens on Cancel, so Enter alone cannot clear it', async () => {
    const radio = writeRadio();
    const root = render({ radio, vfo: VFO });
    await ready(radio.book);

    (root.querySelector('[data-testid="mw-clear-radio/0/0"]') as HTMLElement).click();
    await settle();

    expect(root.querySelector('[data-testid="mw-clear-ask"]')).not.toBeNull();
    expect(document.activeElement).toBe(root.querySelector('[data-testid="mw-clear-cancel"]'));
  });

  /** A window whose radio key can change, with Store or Clear already sent. */
  async function sentThen(action: 'store' | 'clear', overrides: Partial<MemoryWindowRadio>) {
    const radio = writeRadio(overrides);
    const props = proxy({
      radio, local: { onTune: vi.fn(() => true) }, vfo: VFO, onClose: vi.fn(), radioKey: 'epoch-1',
    });
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(MemoryWindow, { target, props });
    flushSync();
    mounted.push(() => { unmount(component); target.remove(); });
    await ready(radio.book);
    const press = (testid: string) => {
      (target.querySelector(`[data-testid="${testid}"]`) as HTMLElement).click();
      flushSync();
    };
    press(action === 'store' ? 'mw-store' : 'mw-clear-radio/0/0');
    press(action === 'store' ? 'mw-store-go' : 'mw-clear-go');
    await settle();
    const notice = () => target.querySelector('[data-testid="mw-write-notice"]')?.textContent?.trim() ?? null;
    return { props, target, press, notice, reconnect: (key: string) => { props.radioKey = key; flushSync(); } };
  }
  const notReady = {
    outcome: 'refused' as const, entry: null, frequencyHz: null, mode: null, message: 'session closed',
  };

  it.each([
    ['store', 'Group 0 · 01 was stored.'],
    ['clear', 'Group 0 · 00 was cleared.'],
  ] as const)('a reconnect with a %s in flight says the result is not known', async (action, ending) => {
    let answer: (result: never) => void = () => {};
    const pending = () => new Promise<never>((resolve) => { answer = resolve; });
    const view = await sentThen(action, { onStore: pending, onClear: pending });
    view.reconnect('epoch-2');
    const unknown = `The radio did not answer in time. It is not known whether ${ending}`;
    expect(view.notice()).toBe(unknown);
    // The late answer belongs to the old connection; a second reconnect changes nothing.
    answer({ ...notReady, group: 0, channel: 1 } as never);
    await settle();
    view.reconnect('epoch-3');
    expect(view.notice()).toBe(unknown);
  });

  it('a reconnect keeps the verdict of a failed Store and the chosen slot', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const view = await sentThen('store', { onStore: async ({ group, channel }) => ({ ...notReady, group, channel }) });
    warn.mockRestore();
    const verdict = 'The radio is not ready. Check Group 0 · 01, then try again in a moment.';
    expect(view.notice()).toBe(verdict);
    view.reconnect('epoch-2');
    expect(view.notice()).toBe(verdict);
    // The next dialog replaces the verdict and opens on the same slot.
    view.press('mw-store');
    expect(view.notice()).toBeNull();
    expect((view.target.querySelector('[data-testid="mw-store-channel"]') as HTMLSelectElement).value).toBe('1');
  });

  it('a reconnect drops a reason that was only true for the lost connection', async () => {
    const message = 'Waiting for the radio to report the current frequency and mode.';
    const view = await sentThen('store', {
      onStore: async ({ group, channel }) => ({ ...notReady, group, channel, message }),
    });
    expect(view.notice()).toBe(message);
    view.reconnect('epoch-2');
    expect(view.notice()).toBeNull();
  });

  it('a reconnect drops the notice of a Store that worked', async () => {
    const view = await sentThen('store', {});
    expect(view.notice()).toContain('Stored in');
    view.reconnect('epoch-2');
    expect(view.notice()).toBeNull();
  });

  it('another radio drops the pending write and its notice', async () => {
    const view = await sentThen('store', { onStore: () => new Promise<never>(() => {}) });
    view.props.radio = writeRadio({ name: 'IC-9700' });
    view.props.radioKey = 'other';
    flushSync();
    expect(view.notice()).toBeNull();
  });

  it('a wiring radio-key change closes the pending Store and Clear dialogs', async () => {
    const radio = writeRadio();
    const props = proxy({
      radio, local: { onTune: vi.fn(() => true) }, vfo: VFO, onClose: vi.fn(), radioKey: 'key-a',
    });
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(MemoryWindow, { target, props });
    flushSync();
    mounted.push(() => { unmount(component); target.remove(); });
    await ready(radio.book);

    // A Store dialog picked but unanswered …
    (target.querySelector('[data-testid="mw-store"]') as HTMLElement).click();
    flushSync();
    expect(target.querySelector('[data-testid="mw-store-channel"]')).not.toBeNull();
    props.radioKey = 'key-b';
    flushSync();
    expect(target.querySelector('[data-testid="mw-store-channel"]')).toBeNull();

    // … and a pending Clear question.
    (target.querySelector('[data-testid="mw-clear-radio/0/0"]') as HTMLElement).click();
    flushSync();
    expect(target.querySelector('[data-testid="mw-clear-ask"]')).not.toBeNull();
    props.radioKey = 'key-c';
    flushSync();
    await Promise.resolve();
    expect(target.querySelector('[data-testid="mw-clear-ask"]')).toBeNull();
  });
});

describe('MOR-6388 a tune request never disappears', () => {
  const seedLocal = () => localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({ 5: { freq: 14_074_000, mode: 'USB', name: 'x' } }));
  const notice = (root: HTMLElement) => root.querySelector('[data-testid="mw-tune-notice"]')?.textContent ?? null;
  it('a RigPlane row is off with the reason in its tooltip, and works once the reason is gone', () => {
    seedLocal();
    const local = proxy({ onTune: vi.fn(() => true), tuneBlockedReason: 'core.memory.window.receiverUnknown' as string | null });
    const root = render({ radio: null, local });
    const row = root.querySelector<HTMLButtonElement>('[data-testid="mw-row-local/5"] button')!;
    expect(row.getAttribute('aria-disabled')).toBe('true');
    expect(row.title).toBe('Waiting for the radio to report which receiver is active.');
    row.click(); flushSync();
    expect(local.onTune).not.toHaveBeenCalled();
    const field = root.querySelector<HTMLInputElement>('.mw-find input')!;
    field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); flushSync();
    expect(notice(root)).toBe('Waiting for the radio to report which receiver is active.');
    local.tuneBlockedReason = null; flushSync();
    expect(notice(root)).toBeNull();
    row.click();
    expect(local.onTune).toHaveBeenCalledWith(14_074_000, 'USB');
  });
  it('a number the handler declines is reported, and the notice goes with the next sent tune', () => {
    const onTuneNumber = vi.fn(() => false);
    const root = render({ radio: radioOf({ readable: false, numberSelect: { first: 1, last: 99 }, onTuneNumber }) });
    const slot = root.querySelector<HTMLElement>('[data-testid="mw-slot-5"]')!;
    slot.click(); flushSync();
    expect(notice(root)).not.toBeNull();
    onTuneNumber.mockReturnValue(true);
    slot.click(); flushSync();
    expect(notice(root)).toBeNull();
  });
});

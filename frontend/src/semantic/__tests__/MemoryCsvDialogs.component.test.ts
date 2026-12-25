import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import MemoryCsvDialogs from '../MemoryCsvDialogs.svelte';
import { loadMemoryChannels, persistMemoryChannels } from '../memory-channels';
import type { MemoryEntryDto } from '../../lib/types/memory-list';
import { localRow, rowFromEntry } from '../memory-window-model';

const cleanups: Array<() => void> = [];
const onImported = vi.fn();

function render(open: 'import' | 'export', props: Record<string, unknown> = {}): void {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(MemoryCsvDialogs, {
    target,
    props: { open, shown: [], entries: null, radioName: null, partial: false, onImported, ...props },
  });
  flushSync();
  cleanups.push(() => { void unmount(component); target.remove(); });
}

const at = (testid: string): HTMLElement | null => document.querySelector(`[data-testid="${testid}"]`);
const click = (testid: string): void => { at(testid)?.click(); flushSync(); };
const disabled = (testid: string): boolean => at(testid)?.getAttribute('aria-disabled') === 'true';

/** Choose a file; the read is a few promise turns away, never a clock. */
async function choose(content: BlobPart, until: string): Promise<void> {
  const input = at('mc-file') as HTMLInputElement;
  const file = new File([content], 'mine.csv', { type: 'text/csv' });
  Object.defineProperty(input, 'files', { configurable: true, value: [file] });
  input.dispatchEvent(new Event('change', { bubbles: true }));
  await vi.waitFor(() => { flushSync(); expect(at(until)).not.toBeNull(); }, { timeout: 20_000 });
}

function pick(testid: string, value: string): void {
  const select = at(testid) as HTMLSelectElement;
  select.value = value;
  select.dispatchEvent(new Event('change', { bubbles: true }));
  flushSync();
}
const options = (testid: string): string[] =>
  [...(at(testid) as HTMLSelectElement).options].map((option) => option.value);

beforeEach(() => { localStorage.clear(); onImported.mockReset(); });
afterEach(() => { while (cleanups.length) cleanups.pop()?.(); });

describe('CSV import dialog', () => {
  it('previews first, writes only on Import, and reports the lost columns', async () => {
    render('import');
    await choose('Location,Name,Frequency,Mode,Power\n1,Alpha,145.5,FM,50W\n2,Beta,7.1,LSB,', 'mc-rows');
    expect(at('mc-row-2')?.textContent).toContain('Alpha');
    expect(at('mc-lost')?.textContent).toContain('Power');
    expect(loadMemoryChannels().size).toBe(0);
    (at('mc-row-3')?.querySelector('input') as HTMLInputElement).click();
    flushSync();
    click('mc-import-go');
    expect(at('mc-imported')?.textContent).toContain('1');
    expect([...loadMemoryChannels()]).toEqual([[1, { freq: 145_500_000, mode: 'FM', name: 'Alpha' }]]);
    expect(onImported).toHaveBeenCalledTimes(1);
  });

  it('says where the channels went and counts the rows skipped for a number in use', async () => {
    const mine = { freq: 7_100_000, mode: 'LSB', name: 'Mine' };
    persistMemoryChannels(new Map([[1, mine]]));
    render('import');
    await choose('Location,Name,Frequency,Mode\n1,Alpha,145.5,FM\n2,Beta,145.6,FM', 'mc-rows');
    expect(at('mc-in-use')?.textContent).toContain('1');
    expect((at('mc-row-2')?.querySelector('input') as HTMLInputElement).checked).toBe(false);
    click('mc-import-go');
    expect(at('mc-imported')?.textContent)
      .toContain("Added to the RigPlane list. The radio's own memory is not changed.");
    expect(at('mc-skipped')?.textContent).toContain('1');
    expect(loadMemoryChannels().get(1)).toEqual(mine);
    expect(loadMemoryChannels().get(2)?.name).toBe('Beta');
  });

  it('lists every failing line and blocks the import', async () => {
    render('import');
    await choose('Location,Name,Frequency,Mode\n1,Alpha,145.5,FM\nx,Beta,7.1,LSB\n3,Gamma,abc,FM', 'mc-errors');
    expect(at('mc-row-3')?.textContent).toContain('Location');
    expect(at('mc-row-4')?.textContent).toContain('Frequency');
    expect(disabled('mc-import-go')).toBe(true);
    click('mc-import-go');
    expect(loadMemoryChannels().size).toBe(0);
  });

  it('renders markup in a name as text', async () => {
    render('import');
    await choose('Location,Name,Frequency,Mode\n1,<img src=x>,145.5,FM', 'mc-rows');
    expect(at('mc-rows')?.querySelector('img')).toBeNull();
    expect(at('mc-row-2')?.textContent).toContain('<img src=x>');
  });

  it('says a file that is not UTF-8 cannot be used', async () => {
    render('import');
    await choose(new Uint8Array([0x4c, 0xe9, 0xff]), 'mc-problem');
    expect(at('mc-problem')?.textContent).toContain('UTF-8');
    expect(at('mc-import-go')).toBeNull();
  });

  it('asks what the columns of an unknown layout hold, then for the missing mode', async () => {
    render('import');
    await choose('Station;QRG\nAlpha;145.5', 'mc-match-0');
    expect(disabled('mc-match-next')).toBe(true);
    for (const [testid, value] of [['mc-match-0', 'name'], ['mc-match-1', 'frequencyHz']]) {
      const select = at(testid) as HTMLSelectElement;
      select.value = value;
      select.dispatchEvent(new Event('change', { bubbles: true }));
      flushSync();
    }
    click('mc-match-next');
    expect(at('mc-row-2')?.textContent).toContain('Alpha');
    expect(disabled('mc-import-go')).toBe(true);
    const mode = at('mc-mode') as HTMLSelectElement;
    mode.value = 'FM';
    mode.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    click('mc-import-go');
    expect(loadMemoryChannels().get(1)).toEqual({ freq: 145_500_000, mode: 'FM', name: 'Alpha' });
  });
});

describe('CSV import dialog: a file that only looks like CHIRP', () => {
  it('asks for the columns when Location has no Frequency beside it', async () => {
    render('import');
    await choose('Location,Name,Freq,Mode\n1,Alpha,145.5,FM', 'mc-match-0');
    click('mc-match-next');
    click('mc-import-go');
    expect(loadMemoryChannels().get(1)).toEqual({ freq: 145_500_000, mode: 'FM', name: 'Alpha' });
  });

  it('offers to match the columns when Location is a town on every row', async () => {
    render('import');
    await choose('Location,Name,Frequency,Mode\nTestville,Alpha,145.5,FM\nNorth Ridge,Beta,145.6,FM', 'mc-errors');
    click('mc-match-open');
    expect((at('mc-match-0') as HTMLSelectElement).value).toBe('not-used');
    click('mc-match-next');
    expect(at('mc-errors')).toBeNull();
    click('mc-import-go');
    expect([...loadMemoryChannels().values()].map((entry) => entry.name)).toEqual(['Alpha', 'Beta']);
  });

  it('does not offer it when only some rows fail', async () => {
    render('import');
    await choose('Location,Name,Frequency,Mode\n1,Alpha,145.5,FM\nx,Beta,145.6,FM', 'mc-errors');
    expect(at('mc-match-open')).toBeNull();
  });
});

describe('CSV import dialog: modes the connected radio does not have', () => {
  const ICOM = ['USB', 'LSB', 'CW', 'CW-R', 'AM', 'FM', 'RTTY', 'RTTY-R'];
  const FTX1 = ['LSB', 'USB', 'CW-U', 'CW-L', 'FM', 'AM', 'FM-N', 'AM-N', 'RTTY-L', 'RTTY-U'];

  it('narrow FM becomes FM on a radio without it, named and counted in the preview', async () => {
    render('import', { modes: ICOM });
    await choose('Location,Name,Frequency,Mode\n1,Alpha,145.5,NFM\n2,Beta,145.6,NFM\n3,Gamma,7.1,LSB', 'mc-rows');
    const label = at('mc-mode-NFM')?.closest('.ui-select')?.querySelector('label')?.textContent;
    expect(label).toContain('NFM');
    expect(label).toContain('2');
    expect((at('mc-mode-NFM') as HTMLSelectElement).value).toBe('FM');
    expect(at('mc-row-2')?.textContent).toContain('NFM → FM');
    expect(at('mc-row-4')?.textContent).not.toContain('→');
    pick('mc-mode-NFM', '');
    expect(disabled('mc-import-go')).toBe(true);
    pick('mc-mode-NFM', 'FM');
    click('mc-import-go');
    expect([...loadMemoryChannels().values()].map((entry) => entry.mode)).toEqual(['FM', 'FM', 'LSB']);
  });

  it('keeps narrow FM on a radio that has it, and asks once per missing mode', async () => {
    render('import', { modes: FTX1 });
    await choose('Location,Name,Frequency,Mode\n1,A,145.5,NFM\n2,B,7.03,CW\n3,C,14.08,RTTY\n4,D,14.1,CW', 'mc-rows');
    expect(at('mc-mode-NFM')).toBeNull();
    expect(options('mc-mode-CW')).toEqual(['', ...FTX1]);
    expect(disabled('mc-import-go')).toBe(true);
    pick('mc-mode-CW', 'CW-U');
    expect(disabled('mc-import-go')).toBe(true);
    pick('mc-mode-RTTY', 'RTTY-L');
    click('mc-import-go');
    expect([...loadMemoryChannels().values()].map((entry) => entry.mode)).toEqual(['FM-N', 'CW-U', 'RTTY-L', 'CW-U']);
  });

  it('a mode of rows that are not chosen does not hold the import', async () => {
    render('import', { modes: ICOM });
    await choose('Location,Name,Frequency,Mode\n1,A,145.5,FM\n2,B,446.1,DMR', 'mc-rows');
    expect(disabled('mc-import-go')).toBe(true);
    (at('mc-row-3')?.querySelector('input') as HTMLInputElement).click();
    flushSync();
    expect(disabled('mc-import-go')).toBe(false);
  });

  it('offers the radio\'s own modes for a row without a mode', async () => {
    render('import', { modes: FTX1 });
    await choose('Location,Name,Frequency\n1,Alpha,7.03', 'mc-mode');
    expect(options('mc-mode')).toEqual(['', ...FTX1]);
  });

  it('without a connected radio every mode is imported as it is', async () => {
    render('import', { modes: [] });
    await choose('Location,Name,Frequency,Mode\n1,A,145.5,NFM\n2,B,446.1,DMR', 'mc-rows');
    expect(at('mc-mode-NFM')).toBeNull();
    click('mc-import-go');
    expect([...loadMemoryChannels().values()].map((entry) => entry.mode)).toEqual(['FM-N', 'DMR']);
  });

  it('recognises a channel it imported before with the replaced mode', async () => {
    persistMemoryChannels(new Map([[1, { freq: 145_500_000, mode: 'FM', name: 'Alpha' }]]));
    render('import', { modes: ICOM });
    await choose('Location,Name,Frequency,Mode\n1,Alpha,145.5,NFM', 'mc-rows');
    expect(at('mc-row-2')?.textContent).toContain('Already in the list');
  });
});

describe('CSV export dialog', () => {
  it('says before saving how many channels have an unknown shift or tone, and where the note is', () => {
    const repeater = (channel: number): MemoryEntryDto => ({
      group: 0, channel, empty: false, status: 'stored', name: 'R', frequencyHz: 145_600_000, mode: 'FM',
      duplex: 'minus', offsetHz: null, toneMode: 'tone', toneCentiHz: null,
    });
    const entries = [repeater(1), repeater(2)];
    render('export', { shown: entries.map((entry) => rowFromEntry(entry, true)), entries });
    expect([...(at('mc-export-losses')?.querySelectorAll('li') ?? [])].map((item) => item.textContent)).toEqual([
      'Channels with an unknown shift, a note is in Comment: 2',
      'Channels with an unknown tone, a note is in Comment: 2',
    ]);
  });

  it('says before saving that reading the file back restores the real mode, with each pair once', () => {
    const row = (channel: number, mode: string) => localRow(channel, { freq: 14_074_000, mode, name: 'D' });
    render('export', { shown: [row(1, 'DATA-U'), row(2, 'DATA-U'), row(3, 'CW-L'), row(4, 'USB')] });
    expect([...(at('mc-export-losses')?.querySelectorAll('li') ?? [])].map((item) => item.textContent)).toEqual([
      'Channels written with the nearest mode for other programs. Reading this file back restores '
      + 'the real mode (USB instead of DATA-U, CWR instead of CW-L) on a radio that has it, unless Mode was changed: 3',
    ]);
  });

  it('names the losses before saving and copies the same text', async () => {
    const writeText = vi.fn(async (_: string) => undefined);
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } });
    try {
      render('export', { shown: [localRow(1, { freq: 7_100_000, mode: 'CW-U', name: '=Alpha' })] });
      expect(at('mc-export-count')?.textContent).toContain('1');
      expect(at('mc-export-losses')?.querySelectorAll('li')).toHaveLength(2);
      click('mc-export-copy');
      await vi.waitFor(() => { flushSync(); expect(at('mc-export-notice')).not.toBeNull(); }, { timeout: 20_000 });
      expect(writeText.mock.calls[0][0]).toContain("1,'=Alpha,7.100000");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('offers nothing to save when no channel is shown', () => {
    render('export');
    expect(disabled('mc-export-save')).toBe(true);
    expect(disabled('mc-export-copy')).toBe(true);
  });
});

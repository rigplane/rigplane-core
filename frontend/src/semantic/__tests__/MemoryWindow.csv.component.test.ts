import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import MemoryWindow from '../MemoryWindow.svelte';
import { persistMemoryChannels } from '../memory-channels';

let cleanup: (() => void) | null = null;
const at = (testid: string): HTMLElement | null => document.querySelector(`[data-testid="${testid}"]`);

function render(modes?: readonly string[]): void {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(MemoryWindow, {
    target,
    props: { radio: null, local: { onTune: vi.fn(() => true), modes }, onClose: vi.fn() },
  });
  flushSync();
  cleanup = () => { void unmount(component); target.remove(); };
}

beforeEach(() => localStorage.clear());
afterEach(() => { cleanup?.(); cleanup = null; });

describe('MemoryWindow — CSV', () => {
  it('an import into the empty list shows its channels, outside the window section', async () => {
    render();
    expect(at('mc-export-open')?.getAttribute('aria-disabled')).toBe('true');
    at('mc-import-open')?.click();
    flushSync();
    const input = at('mc-file') as HTMLInputElement;
    expect(at('memory-window')?.contains(input)).toBe(false);
    const file = new File(['Location,Name,Frequency,Mode\n5,Alpha,145.5,FM'], 'a.csv');
    Object.defineProperty(input, 'files', { configurable: true, value: [file] });
    input.dispatchEvent(new Event('change', { bubbles: true }));
    await vi.waitFor(() => { flushSync(); expect(at('mc-rows')).not.toBeNull(); }, { timeout: 20_000 });
    at('mc-import-go')?.click();
    flushSync();
    expect(at('mw-row-local/5')?.textContent).toContain('Alpha');
  });

  it('hands the radio\'s modes to the import', async () => {
    render(['USB', 'FM']);
    at('mc-import-open')?.click();
    flushSync();
    const input = at('mc-file') as HTMLInputElement;
    const file = new File(['Location,Name,Frequency,Mode\n5,Alpha,145.5,NFM'], 'a.csv');
    Object.defineProperty(input, 'files', { configurable: true, value: [file] });
    input.dispatchEvent(new Event('change', { bubbles: true }));
    await vi.waitFor(() => { flushSync(); expect(at('mc-rows')).not.toBeNull(); }, { timeout: 20_000 });
    expect(at('mc-row-2')?.textContent).toContain('NFM → FM');
  });

  it('exports the rows the search leaves', () => {
    persistMemoryChannels(new Map([
      [1, { freq: 145_500_000, mode: 'FM', name: 'Alpha' }],
      [2, { freq: 7_100_000, mode: 'LSB', name: 'Beta' }],
    ]));
    render();
    const search = document.querySelector<HTMLInputElement>('.mw-find input')!;
    search.value = 'Beta';
    search.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    at('mc-export-open')?.click();
    flushSync();
    expect(at('mc-export-count')?.textContent).toMatch(/\b1$/);
  });
});

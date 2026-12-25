import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import MemoryNumberGrid from '../MemoryNumberGrid.svelte';

const mounted: Array<() => void> = [];

function render(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(MemoryNumberGrid, {
    target,
    props: { first: 1, last: 5, onTune: vi.fn(() => true), ...props },
  });
  flushSync();
  mounted.push(() => { unmount(component); target.remove(); });
  return target;
}

afterEach(() => { while (mounted.length) mounted.pop()?.(); });

describe('MemoryNumberGrid', () => {
  it('renders the inclusive channel bounds and tunes by number', () => {
    const onTune = vi.fn(() => true);
    const root = render({ first: 3, last: 6, onTune });
    expect(root.querySelector('[data-testid="mw-slot-2"]')).toBeNull();
    expect(root.querySelector('[data-testid="mw-slot-3"]')?.textContent).toBe('03');
    expect(root.querySelector('[data-testid="mw-slot-6"]')?.textContent).toBe('06');
    expect(root.querySelector('[data-testid="mw-slot-7"]')).toBeNull();

    (root.querySelector('[data-testid="mw-slot-4"]') as HTMLElement).click();
    expect(onTune).toHaveBeenCalledWith(4);
  });

  it('the "?" toggles the explanation and Escape closes it', () => {
    const root = render();
    const tooltip = root.querySelector('[data-testid="mw-why-tooltip"]') as HTMLElement;
    expect(tooltip.classList.contains('is-open')).toBe(false);

    (root.querySelector('[data-testid="mw-why"]') as HTMLElement).click();
    flushSync();
    expect(tooltip.classList.contains('is-open')).toBe(true);

    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    flushSync();
    expect(tooltip.classList.contains('is-open')).toBe(false);
  });
});

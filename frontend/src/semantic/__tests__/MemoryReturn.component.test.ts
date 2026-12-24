import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import MemoryReturn from '../MemoryReturn.svelte';
import { MEMORY_TAG_LEAVE_CONTEXT_KEY } from '../../primitives/memory-tag/memory-tag';
import { memoryChannelTag } from '$lib/runtime/props/panel-props';

const TAG = memoryChannelTag({
  tuningSource: null, memoryChannel: null, memoryChannelName: null,
  lastCommandedSource: 'memory', lastRecalledGroup: 0, lastRecalledChannel: 4,
});
let mounted: ReturnType<typeof mount> | undefined;

function render(tag: typeof TAG, leave: { label: string; run: () => void } | null): HTMLElement {
  const target = document.createElement('div');
  mounted = mount(MemoryReturn, {
    target, props: { tag }, context: new Map([[MEMORY_TAG_LEAVE_CONTEXT_KEY, () => leave]]),
  });
  flushSync();
  return target;
}

afterEach(() => { if (mounted) unmount(mounted); mounted = undefined; });

describe('MemoryReturn (MOR-5861)', () => {
  it('shows the channel and one button that returns to the VFO', () => {
    const run = vi.fn();
    const target = render(TAG, { label: 'Return to VFO', run });
    expect(target.querySelector('[data-memory-tag]')?.textContent).toBe('MEM 4');
    const buttons = target.querySelectorAll('button');
    expect([...buttons].map((b) => b.textContent?.trim())).toEqual(['Return to VFO']);
    buttons[0].click();
    expect(run).toHaveBeenCalledOnce();
  });

  it('keeps the channel but offers no button on a radio that cannot switch', () => {
    const target = render(TAG, null);
    expect(target.querySelector('[data-memory-tag]')?.textContent).toBe('MEM 4');
    expect(target.querySelector('button')).toBeNull();
  });

  it('draws nothing in the VFO mode', () => {
    expect(render(null, { label: 'Return to VFO', run: () => {} }).textContent?.trim()).toBe('');
  });
});

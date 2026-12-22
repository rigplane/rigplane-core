import { afterEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import { readFileSync } from 'node:fs';

const handlers = vi.hoisted(() => ({
  // `onRecall` answers the way the real handler does: `false`, or a promise.
  onRecall: vi.fn<() => false | Promise<boolean>>(() => false), onStore: vi.fn(() => false), onClear: vi.fn(() => false),
}));
const props = vi.hoisted(() => ({ activeFreqHz: 14_074_000, activeMode: 'USB', vfoIdentityKnown: true }));
vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveMemoryPanelProps: () => props,
  getMemoryHandlers: () => handlers,
}));

import MemoryPanel from '../MemoryPanel.svelte';

let component: ReturnType<typeof mount> | undefined;
afterEach(() => { if (component) unmount(component); component = undefined; localStorage.clear(); vi.clearAllMocks(); });

describe('MOR-1409 A05a MemoryPanel authority boundary', () => {
  it('uses the adapter-bound handlers instead of raw runtime command sends', () => {
    const source = readFileSync('src/components-v2/panels/MemoryPanel.svelte', 'utf8');
    expect(source).toContain('getMemoryHandlers');
    expect(source).not.toContain("from '$lib/runtime'");
    expect(source).not.toMatch(/\bruntime\.send\b/);
    // MOR-6150: the recall highlight waits for the server-reported outcome
    // the handler returns; nothing highlights on the click itself, and an
    // acceptance lands unless a later click was already accepted.
    expect(source).toMatch(/const outcome = memory\.onRecall\(ch\);\s+\/\/ `false`: nothing was sent — the highlight must not move\.\s+if \(!outcome\) return;/);
    expect(source).toMatch(/void outcome\.then\(\(accepted\) => \{\s+if \(!accepted \|\| token <= acceptedToken\) return;\s+acceptedToken = token;\s+selectedChannel = ch;\s+\}\);/);
    expect(source).toMatch(/if \(!memory\.onStore\(ch, freq, mode\)\) return;/);
    expect(source).toMatch(/if \(!memory\.onClear\(ch\)\) return;/);
    expect(source).not.toMatch(/(?:getCommandLifecycles|onCommandDelivery|onControlSessionTransition)/);
  });

  it('moves the highlight to an accepted recall unless a later one was already accepted (MOR-6150)', async () => {
    localStorage.setItem('rigplane:memory-channels', JSON.stringify({
      2: { freq: 7_100_000, mode: 'LSB', name: 'saved' },
      5: { freq: 14_074_000, mode: 'USB', name: 'net' },
    }));
    const answers: Array<(accepted: boolean) => void> = [];
    handlers.onRecall.mockImplementation(() => new Promise<boolean>((resolve) => { answers.push(resolve); }));
    const row = (ch: number) => document.querySelector(`[data-channel="${ch}"]`);
    const selected = (ch: number) => row(ch)?.classList.contains('selected');
    const recall = async (ch: number) => {
      (row(ch)!.querySelector('.recall-btn') as HTMLButtonElement).click();
      await tick();
    };
    const answer = async (index: number, accepted: boolean) => {
      answers[index]!(accepted);
      await Promise.resolve();
      await tick();
    };
    try {
      component = mount(MemoryPanel, { target: document.body });
      await tick();
      // 02 then 05 at once; the radio accepts 02 and refuses 05.
      await recall(2);
      await recall(5);
      await answer(0, true);
      expect(selected(2)).toBe(true);
      await answer(1, false);
      expect(selected(2)).toBe(true);
      expect(selected(5)).toBe(false);
      // The other order: 05 is accepted first, so 02's late acceptance
      // must not pull the highlight back — the radio is on 05.
      answers.length = 0;
      await recall(2);
      await recall(5);
      await answer(1, true);
      await answer(0, true);
      expect(selected(5)).toBe(true);
      expect(selected(2)).toBe(false);
    } finally {
      handlers.onRecall.mockImplementation(() => false);
    }
  });

  it('does not mutate action-local state or persistence after a rejected clear', async () => {
    handlers.onStore.mockReturnValueOnce(true);
    component = mount(MemoryPanel, { target: document.body });
    await tick();
    (document.querySelector('.store-btn') as HTMLButtonElement).click();
    await tick();
    (document.querySelector('.store-confirm') as HTMLButtonElement).click();
    await tick();
    // MOR-6150: the store-bar's Store only asks; the dialog's confirm sends.
    (document.querySelector('[data-testid="confirm-dialog-confirm"]') as HTMLButtonElement).click();
    await tick();
    (document.querySelector('.clear-btn') as HTMLButtonElement).click();
    await tick();
    (document.querySelector('.clear-confirm') as HTMLButtonElement).click();
    await tick();
    expect(handlers.onClear).toHaveBeenCalledWith(1);
    expect(document.querySelector('.ch-freq')?.textContent).toContain('14.074');
    expect(localStorage.getItem('rigplane:memory-channels')).toContain('14074000');
  });

  it('updates accepted recall/store/clear local state and persists the catalog changes', async () => {
    localStorage.setItem('rigplane:memory-channels', JSON.stringify({
      2: { freq: 7_100_000, mode: 'LSB', name: 'saved' },
    }));
    handlers.onRecall.mockResolvedValueOnce(true);
    handlers.onStore.mockReturnValueOnce(true);
    handlers.onClear.mockReturnValueOnce(true);
    component = mount(MemoryPanel, { target: document.body });
    await tick();

    (document.querySelector('[data-channel="2"] .recall-btn') as HTMLButtonElement).click();
    await Promise.resolve();
    await tick();
    expect(document.querySelector('[data-channel="2"]')?.classList.contains('selected')).toBe(true);

    (document.querySelector('.store-btn') as HTMLButtonElement).click();
    await tick();
    (document.querySelector('.store-confirm') as HTMLButtonElement).click();
    await tick();
    // MOR-6150: Store always asks first; nothing is stored until the
    // dialog's own confirm runs.
    expect(handlers.onStore).not.toHaveBeenCalled();
    (document.querySelector('[data-testid="confirm-dialog-confirm"]') as HTMLButtonElement).click();
    await tick();
    expect(document.querySelector('[data-channel="1"] .ch-freq')?.textContent).toContain('14.074');
    expect(JSON.parse(localStorage.getItem('rigplane:memory-channels') ?? '{}')).toMatchObject({
      1: { freq: 14_074_000, mode: 'USB', name: '' },
    });

    (document.querySelector('[data-channel="1"] .clear-btn') as HTMLButtonElement).click();
    await tick();
    (document.querySelector('[data-channel="1"] .clear-confirm') as HTMLButtonElement).click();
    await tick();
    expect(document.querySelector('[data-channel="1"]')).toBeNull();
    expect(JSON.parse(localStorage.getItem('rigplane:memory-channels') ?? '{}')).not.toHaveProperty('1');
  });

  it('keeps local selection and catalog unchanged after rejected or exceptional actions', async () => {
    const original = JSON.stringify({ 2: { freq: 7_100_000, mode: 'LSB', name: 'saved' } });
    localStorage.setItem('rigplane:memory-channels', original);
    component = mount(MemoryPanel, { target: document.body });
    await tick();

    (document.querySelector('[data-channel="2"] .recall-btn') as HTMLButtonElement).click();
    await tick();
    expect(document.querySelector('[data-channel="2"]')?.classList.contains('selected')).toBe(false);
    (document.querySelector('.store-btn') as HTMLButtonElement).click();
    await tick();
    (document.querySelector('.store-confirm') as HTMLButtonElement).click();
    await tick();
    // MOR-6150: the store-bar's Store only opens the dialog; a rejected
    // store still writes nothing once the dialog's confirm runs.
    (document.querySelector('[data-testid="confirm-dialog-confirm"]') as HTMLButtonElement).click();
    await tick();
    (document.querySelector('[data-channel="2"] .clear-btn') as HTMLButtonElement).click();
    await tick();
    (document.querySelector('[data-channel="2"] .clear-confirm') as HTMLButtonElement).click();
    await tick();
    expect(localStorage.getItem('rigplane:memory-channels')).toBe(original);
    expect(document.querySelector('[data-channel="2"] .ch-freq')?.textContent).toContain('7.100');

    const preventUnhandled = (event: ErrorEvent) => event.preventDefault();
    window.addEventListener('error', preventUnhandled);
    try {
      handlers.onRecall.mockImplementationOnce(() => { throw new Error('recall failure'); });
      (document.querySelector('[data-channel="2"] .recall-btn') as HTMLButtonElement).click();
      await tick();
      expect(document.querySelector('[data-channel="2"]')?.classList.contains('selected')).toBe(false);
      handlers.onStore.mockImplementationOnce(() => { throw new Error('store failure'); });
      (document.querySelector('.store-confirm') as HTMLButtonElement).click();
      await tick();
      (document.querySelector('[data-testid="confirm-dialog-confirm"]') as HTMLButtonElement).click();
      await tick();
      handlers.onClear.mockImplementationOnce(() => { throw new Error('clear failure'); });
      (document.querySelector('[data-channel="2"] .clear-confirm') as HTMLButtonElement).click();
      await tick();
      expect(localStorage.getItem('rigplane:memory-channels')).toBe(original);
    } finally {
      window.removeEventListener('error', preventUnhandled);
    }
  });
});

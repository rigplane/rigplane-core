import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';
import FrequencyEntryDialog from '../FrequencyEntryDialog.svelte';

const content = createRawSnippet(() => ({
  render: () => '<div><input data-dialog-input><button type="button">Set</button></div>',
}));

let target: HTMLDivElement;
let trigger: HTMLButtonElement;
beforeEach(() => {
  target = document.createElement('div');
  trigger = document.createElement('button');
  document.body.append(trigger, target);
});
afterEach(() => {
  target.remove();
  trigger.remove();
});

describe('FrequencyEntryDialog', () => {
  it('autofocuses its entry and Escape cancels, closes, and restores trigger focus', async () => {
    const onclose = vi.fn();
    const props = proxy({ open: true, targetLabel: 'VFO B', returnFocus: trigger, onclose, children: content });
    trigger.focus();
    const component = mount(FrequencyEntryDialog, { target, props });
    flushSync();
    await Promise.resolve();
    const dialog = target.querySelector<HTMLElement>('[role="dialog"]')!;
    const input = target.querySelector<HTMLInputElement>('[data-dialog-input]')!;
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    expect(dialog.textContent).toContain('VFO B');
    expect(document.activeElement).toBe(input);

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    expect(onclose).toHaveBeenCalledOnce();
    props.open = false;
    flushSync();
    await Promise.resolve();
    expect(target.querySelector('[role="dialog"]')).toBeNull();
    expect(document.activeElement).toBe(trigger);
    unmount(component);
  });

  it('cancels only a direct backdrop click', () => {
    const onclose = vi.fn();
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, targetLabel: 'VFO A', onclose, children: content },
    });
    flushSync();
    target.querySelector<HTMLElement>('[data-testid="frequency-entry-dialog-panel"]')?.click();
    expect(onclose).not.toHaveBeenCalled();
    target.querySelector<HTMLElement>('[data-testid="frequency-entry-dialog-backdrop"]')?.click();
    expect(onclose).toHaveBeenCalledOnce();
    unmount(component);
  });

  it('announces command lifecycle feedback', () => {
    const props = proxy({
      open: true, targetLabel: 'VFO B', status: 'Waiting for readback', children: content,
    });
    const component = mount(FrequencyEntryDialog, { target, props });
    flushSync();
    expect(target.querySelector('[role="status"]')?.textContent).toBe('Waiting for readback');
    props.status = 'Frequency confirmed.';
    flushSync();
    expect(target.querySelector('[role="status"]')?.textContent).toBe('Frequency confirmed.');
    unmount(component);
  });

  it('takes its own heading and close label (MOR-4220: the Memory dialog)', () => {
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, title: 'Memory', closeLabel: 'Close', children: content },
    });
    flushSync();
    const dialog = target.querySelector<HTMLElement>('[role="dialog"]')!;
    const heading = dialog.querySelector('h2')!;
    expect(heading.textContent).toBe('Memory');
    expect(dialog.getAttribute('aria-labelledby')).toBe(heading.id);
    expect(dialog.querySelector('button.close')?.getAttribute('aria-label')).toBe('Close');
    unmount(component);
  });

  it('closes on Escape and pulls Tab back inside after focus fell out of it (MOR-4220)', async () => {
    const onclose = vi.fn();
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, targetLabel: 'VFO A', onclose, children: content },
    });
    flushSync();
    await Promise.resolve();
    (document.activeElement as HTMLElement).blur();
    expect(document.activeElement).toBe(document.body);

    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
    expect(document.activeElement).toBe(target.querySelector('[data-dialog-input]'));
    expect(onclose).not.toHaveBeenCalled();

    // The closing Escape never reaches a global shortcut listener.
    const shortcut = vi.fn();
    window.addEventListener('keydown', shortcut);
    (document.activeElement as HTMLElement).blur();
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    expect(onclose).toHaveBeenCalledOnce();
    expect(shortcut).not.toHaveBeenCalled();
    // A key the dialog itself handled is not handled twice.
    target.querySelector<HTMLElement>('[data-dialog-input]')!.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    expect(onclose).toHaveBeenCalledTimes(2);
    expect(shortcut).not.toHaveBeenCalled();
    window.removeEventListener('keydown', shortcut);
    unmount(component);
  });

  it('keeps main-screen shortcuts from firing through the open dialog (MOR-6204)', async () => {
    const onclose = vi.fn();
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, title: 'Memory', hideHeader: true, onclose, children: content },
    });
    flushSync();
    await Promise.resolve();
    const shortcut = vi.fn();
    window.addEventListener('keydown', shortcut);

    // A key pressed on a control inside the dialog (VFO arrows, V, F1…)
    // never reaches the window-level shortcut handler.
    const input = target.querySelector<HTMLElement>('[data-dialog-input]')!;
    const arrow = new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true, cancelable: true });
    input.dispatchEvent(arrow);
    expect(shortcut).not.toHaveBeenCalled();
    expect(arrow.defaultPrevented).toBe(false); // the control's own key still works

    // Clicking the window title drops focus to <body>; a key pressed there is
    // swallowed as well — the modal dialog owns the keyboard while open.
    (document.activeElement as HTMLElement).blur();
    expect(document.activeElement).toBe(document.body);
    const keyV = new KeyboardEvent('keydown', { key: 'v', bubbles: true, cancelable: true });
    document.body.dispatchEvent(keyV);
    expect(shortcut).not.toHaveBeenCalled();
    expect(keyV.defaultPrevented).toBe(true);
    expect(onclose).not.toHaveBeenCalled();

    // Escape and Tab keep their dialog behaviour.
    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    expect(onclose).toHaveBeenCalledOnce();
    expect(shortcut).not.toHaveBeenCalled();
    window.removeEventListener('keydown', shortcut);
    unmount(component);
  });

  it('drops the frame header for a window that brings its own (MOR-6204)', () => {
    const onclose = vi.fn();
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, title: 'Memory', hideHeader: true, onclose, children: content },
    });
    flushSync();
    const dialog = target.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(dialog.querySelector('header')).toBeNull();
    expect(dialog.getAttribute('aria-label')).toBe('Memory');
    expect(dialog.getAttribute('aria-labelledby')).toBeNull();
    target.querySelector<HTMLElement>('[data-testid="frequency-entry-dialog-backdrop"]')?.click();
    expect(onclose).toHaveBeenCalledOnce();
    unmount(component);
  });

  it('keeps the global force-off UNKEY reachable by keyboard while modal (MOR-6204 SAFETY)', async () => {
    const onclose = vi.fn();
    // The AppGlobalHost force-off control, mounted outside the dialog.
    const unkey = document.createElement('button');
    unkey.setAttribute('data-tx-force-off', '');
    unkey.textContent = 'UNKEY';
    document.body.appendChild(unkey);
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, title: 'Memory', hideHeader: true, onclose, children: content },
    });
    flushSync();
    await Promise.resolve();
    try {
      // Tab from the last control inside the dialog steps OUT — onto exactly
      // the force-off UNKEY, the one allowed step outside a modal dialog.
      const setButton = target.querySelector<HTMLButtonElement>('.content button')!;
      setButton.focus();
      setButton.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
      expect(document.activeElement).toBe(unkey);

      // The UNKEY's own keys are never swallowed by the modal: Enter is not
      // cancelled and does not close the dialog.
      const enter = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
      unkey.dispatchEvent(enter);
      expect(enter.defaultPrevented).toBe(false);
      expect(onclose).not.toHaveBeenCalled();

      // Tab from the UNKEY steps back into the dialog's cycle.
      unkey.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
      expect(target.contains(document.activeElement)).toBe(true);

      // Shift+Tab from the first control reaches the UNKEY backwards.
      const input = target.querySelector<HTMLInputElement>('[data-dialog-input]')!;
      input.focus();
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true }));
      expect(document.activeElement).toBe(unkey);
    } finally {
      unmount(component);
      unkey.remove();
    }
  });

  it('never lets a key on the focused force-off UNKEY reach the layout shortcuts (MOR-6204 SAFETY)', async () => {
    // The window open during a latched transmit, the global UNKEY holding
    // focus: a letter key pressed there must not fire a radio shortcut
    // behind the dialog (`x` would send a RIT/XIT command). Enter and Space
    // keep activating UNKEY, Tab stays in the cycle.
    const onclose = vi.fn();
    const unkey = document.createElement('button');
    unkey.setAttribute('data-tx-force-off', '');
    unkey.textContent = 'UNKEY';
    document.body.appendChild(unkey);
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, title: 'Memory', hideHeader: true, onclose, children: content },
    });
    flushSync();
    await Promise.resolve();
    const shortcut = vi.fn();
    window.addEventListener('keydown', shortcut);
    try {
      unkey.focus();
      expect(document.activeElement).toBe(unkey);

      const keyX = new KeyboardEvent('keydown', { key: 'x', bubbles: true, cancelable: true });
      unkey.dispatchEvent(keyX);
      expect(shortcut).not.toHaveBeenCalled(); // the layout never sees it
      expect(keyX.defaultPrevented).toBe(true); // and nothing else acts on it
      expect(onclose).not.toHaveBeenCalled();

      // Enter and Space still ACTIVATE the button: never cancelled, and the
      // window-level shortcut listener does not see them either.
      for (const key of ['Enter', ' ']) {
        const press = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });
        unkey.dispatchEvent(press);
        expect(press.defaultPrevented).toBe(false);
        expect(shortcut).not.toHaveBeenCalled();
      }
      expect(onclose).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener('keydown', shortcut);
      unmount(component);
      unkey.remove();
    }
  });

  it('keeps the frequency-entry heading and close label by default', () => {
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, targetLabel: 'VFO A', children: content },
    });
    flushSync();
    expect(target.querySelector('h2')?.textContent).toBe('Set frequency — VFO A');
    expect(target.querySelector('button.close')?.getAttribute('aria-label')).toBe('Close frequency entry');
    unmount(component);
  });

  // MOR-6382: the field keeps the previous draft, so opening selects it —
  // the next keystroke replaces it instead of appending to it.
  it('selects the entry text on open so typing replaces it', async () => {
    const filled = createRawSnippet(() => ({
      render: () => '<div><input data-dialog-input value="14.305"></div>',
    }));
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, targetLabel: 'VFO B', children: filled },
    });
    flushSync();
    await Promise.resolve();
    const input = target.querySelector<HTMLInputElement>('[data-dialog-input]')!;
    expect(document.activeElement).toBe(input);
    expect(input.selectionStart).toBe(0);
    expect(input.selectionEnd).toBe('14.305'.length);
    unmount(component);
  });

  // MOR-7237: opened by typing a digit, the field starts with that digit and
  // the next key continues it, also over a draft the field kept.
  it('starts with the typed text and the caret after it', async () => {
    const filled = createRawSnippet(() => ({
      render: () => '<div><input data-dialog-input value="14.305"></div>',
    }));
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, targetLabel: 'VFO B', initialText: '7', children: filled },
    });
    flushSync();
    const input = target.querySelector<HTMLInputElement>('[data-dialog-input]')!;
    const onInput = vi.fn();
    input.addEventListener('input', onInput);
    await Promise.resolve();
    expect(document.activeElement).toBe(input);
    expect(input.value).toBe('7');
    expect([input.selectionStart, input.selectionEnd]).toEqual([1, 1]);
    expect(onInput).toHaveBeenCalledOnce();
    unmount(component);
  });

  // The select-on-open must not throw when the first control carries no
  // selectable text (MOR-4220's Memory dialog opens on buttons).
  it('opens safely when the first control is not a text field', async () => {
    const buttonFirst = createRawSnippet(() => ({
      render: () => '<div><button type="button">Set</button></div>',
    }));
    const component = mount(FrequencyEntryDialog, {
      target, props: { open: true, targetLabel: 'VFO B', children: buttonFirst },
    });
    flushSync();
    await Promise.resolve();
    expect(document.activeElement).toBe(target.querySelector('button:not(.close)'));
    unmount(component);
  });
});

import { afterEach, describe, expect, it } from 'vitest';
import { queryFocusable, trapTab } from '../dialog-behaviour';

/**
 * MOR-6204: while the global force-off UNKEY is shown (an extra in the Tab
 * cycle), forward Tab used to stall on a CSS-hidden control inside the
 * window — the Memory window's group rail is `display: none` below its
 * container breakpoint but still matches the focusable selector, and
 * focusing it is a no-op, so the cycle never advanced. Hidden controls are
 * skipped: the cycle walks only controls that can take focus.
 */
describe('dialog-behaviour — CSS-hidden controls (MOR-6204)', () => {
  const panels: HTMLElement[] = [];

  function panelWith(...children: HTMLElement[]): HTMLElement {
    const panel = document.createElement('div');
    panel.append(...children);
    document.body.appendChild(panel);
    panels.push(panel);
    return panel;
  }

  afterEach(() => {
    while (panels.length) panels.pop()?.remove();
  });

  const tab = (shiftKey = false) => new KeyboardEvent('keydown', { key: 'Tab', shiftKey, cancelable: true });

  it('a display:none control is not in the focusable list', () => {
    const first = document.createElement('button');
    const hidden = document.createElement('button');
    hidden.style.display = 'none';
    const last = document.createElement('button');
    const panel = panelWith(first, hidden, last);

    expect(queryFocusable(panel)).toEqual([first, last]);
  });

  it('a control inside a display:none ancestor is skipped too, as is the hidden attribute', () => {
    const first = document.createElement('button');
    const hiddenRail = document.createElement('nav');
    hiddenRail.style.display = 'none';
    const railButton = document.createElement('button');
    hiddenRail.appendChild(railButton);
    const attributeHidden = document.createElement('button');
    attributeHidden.hidden = true;
    const last = document.createElement('button');
    const panel = panelWith(first, hiddenRail, attributeHidden, last);

    expect(queryFocusable(panel)).toEqual([first, last]);
  });

  it('forward Tab steps over the hidden control instead of stalling on it', () => {
    const first = document.createElement('button');
    const hidden = document.createElement('button');
    hidden.style.display = 'none';
    const last = document.createElement('button');
    const panel = panelWith(first, hidden, last);
    // The global force-off UNKEY joins the cycle as the one extra outside
    // the panel — the combination that stalled.
    const unkey = document.createElement('button');
    document.body.appendChild(unkey);
    try {
      first.focus();
      expect(trapTab(panel, tab(), undefined, [unkey])).toBe(true);
      expect(document.activeElement).toBe(last); // not the hidden control

      last.focus();
      trapTab(panel, tab(), undefined, [unkey]);
      expect(document.activeElement).toBe(unkey); // then the extra

      unkey.focus();
      trapTab(panel, tab(), undefined, [unkey]);
      expect(document.activeElement).toBe(first); // and wraps, still skipping it

      first.focus();
      trapTab(panel, tab(true), undefined, [unkey]);
      expect(document.activeElement).toBe(unkey); // Shift+Tab wraps backwards
    } finally {
      unkey.remove();
    }
  });
});

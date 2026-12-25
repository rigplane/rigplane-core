import { afterEach, describe, expect, it } from 'vitest';
import { queryFocusable, topOverlayClaimsEscape, trapTab } from '../dialog-behaviour';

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

/**
 * MOR-6205: `trapTab` reports honestly — true only when it moved focus.
 * A caller that stops (preventDefault) on true must leave a false alone
 * so the browser's own Tab step walks the middle of the cycle.
 */
describe('dialog-behaviour — trapTab return contract (MOR-6205)', () => {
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

  it('a middle Tab without extras is left to the browser: false, nothing prevented', () => {
    const first = document.createElement('button');
    const middle = document.createElement('button');
    const last = document.createElement('button');
    const panel = panelWith(first, middle, last);

    middle.focus();
    const event = tab();
    expect(trapTab(panel, event)).toBe(false);
    expect(event.defaultPrevented).toBe(false);
    expect(document.activeElement).toBe(middle);
  });

  it('a middle Shift+Tab without extras is left to the browser too', () => {
    const first = document.createElement('button');
    const middle = document.createElement('button');
    const last = document.createElement('button');
    const panel = panelWith(first, middle, last);

    middle.focus();
    const event = tab(true);
    expect(trapTab(panel, event)).toBe(false);
    expect(event.defaultPrevented).toBe(false);
    expect(document.activeElement).toBe(middle);
  });

  it('the edges still wrap without extras: last+Tab goes first, first+Shift+Tab goes last', () => {
    const first = document.createElement('button');
    const middle = document.createElement('button');
    const last = document.createElement('button');
    const panel = panelWith(first, middle, last);

    last.focus();
    expect(trapTab(panel, tab())).toBe(true);
    expect(document.activeElement).toBe(first);

    first.focus();
    expect(trapTab(panel, tab(true))).toBe(true);
    expect(document.activeElement).toBe(last);
  });

  it('a middle Tab with extras steps to the next control in the combined cycle', () => {
    const first = document.createElement('button');
    const middle = document.createElement('button');
    const last = document.createElement('button');
    const panel = panelWith(first, middle, last);
    const unkey = document.createElement('button');
    document.body.appendChild(unkey);
    try {
      middle.focus();
      const event = tab();
      expect(trapTab(panel, event, undefined, [unkey])).toBe(true);
      expect(event.defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(last); // one step on, not a wrap
    } finally {
      unkey.remove();
    }
  });

  it('Tab with focus outside the cycle is left to the browser', () => {
    const first = document.createElement('button');
    const last = document.createElement('button');
    const panel = panelWith(first, last);
    const unkey = document.createElement('button');
    document.body.appendChild(unkey);
    try {
      (document.body as HTMLElement).focus?.();
      const event = tab();
      expect(trapTab(panel, event, undefined, [unkey])).toBe(false);
      expect(event.defaultPrevented).toBe(false);
    } finally {
      unkey.remove();
    }
  });
});

/**
 * MOR-6205: Escape closes only the topmost thing — a menu list or a
 * confirm popup on top of the dialog claims the key. A closed native
 * select claims nothing: an open select popup handles Escape inside the
 * browser, so any keydown the page sees from a select is a closed one
 * and must close the dialog.
 */
describe('dialog-behaviour — topOverlayClaimsEscape (MOR-6205)', () => {
  it('claims Escape inside a UiMenu list', () => {
    const layer = document.createElement('div');
    layer.setAttribute('data-testid', 'ui-menu-layer');
    const menu = document.createElement('div');
    menu.setAttribute('role', 'menu');
    const row = document.createElement('button');
    row.setAttribute('role', 'menuitem');
    menu.appendChild(row);
    layer.appendChild(menu);
    document.body.appendChild(layer);
    try {
      expect(topOverlayClaimsEscape(row)).toBe(true);
    } finally {
      layer.remove();
    }
  });

  it('claims Escape inside a ConfirmDialog popup', () => {
    const popup = document.createElement('div');
    popup.setAttribute('role', 'alertdialog');
    const confirm = document.createElement('button');
    popup.appendChild(confirm);
    document.body.appendChild(popup);
    try {
      expect(topOverlayClaimsEscape(confirm)).toBe(true);
    } finally {
      popup.remove();
    }
  });

  it('does not claim Escape on a closed native select (MOR-6205 regression)', () => {
    // Fails before the fix (claimed `select`, so Escape on the focused
    // closed select never reached the dialog): an open select popup
    // handles Escape inside the browser and no keydown reaches the page,
    // so any keydown the page sees from a select is a closed one.
    const select = document.createElement('select');
    document.body.appendChild(select);
    try {
      expect(topOverlayClaimsEscape(select)).toBe(false);
    } finally {
      select.remove();
    }
  });

  it('does not claim Escape on a plain dialog control', () => {
    const button = document.createElement('button');
    document.body.appendChild(button);
    try {
      expect(topOverlayClaimsEscape(button)).toBe(false);
      expect(topOverlayClaimsEscape(null)).toBe(false);
    } finally {
      button.remove();
    }
  });
});

describe('dialog-behaviour — what counts as focusable (MOR-6318)', () => {
  afterEach(() => { document.body.innerHTML = ''; });

  function panel(html: string): HTMLElement {
    const root = document.createElement('div');
    root.innerHTML = html;
    document.body.appendChild(root);
    return root;
  }

  it('a folded details block offers its summary, not its content', () => {
    const root = panel(
      '<button id="a"></button><details><summary id="s">More</summary><summary id="s2"></summary><input id="in"></details><a id="l" href="#x">x</a><button id="z"></button>',
    );
    const ids = () => queryFocusable(root).map((element) => element.id);
    expect(ids()).toEqual(['a', 's', 'l', 'z']);
    root.querySelector('details')!.open = true;
    expect(ids()).toEqual(['a', 's', 'in', 'l', 'z']);
  });

  it('Tab reaches the summary while the force-off UNKEY is shown', () => {
    const root = panel('<button id="a"></button><details><summary id="s" tabindex="0">More</summary></details>');
    const unkey = document.createElement('button');
    document.body.appendChild(unkey);
    root.querySelector<HTMLElement>('#a')!.focus();
    trapTab(root, new KeyboardEvent('keydown', { key: 'Tab', cancelable: true }), undefined, [unkey]);
    expect(document.activeElement?.id).toBe('s');
  });

  it('without checkVisibility a control hidden by a stylesheet is skipped', () => {
    const root = panel('<style>.rail { display: none } .ghost { visibility: hidden }</style>'
      + '<button id="a"></button><nav class="rail"><button id="r"></button></nav><button id="g" class="ghost"></button>');
    expect(typeof root.checkVisibility).toBe('undefined');
    expect(queryFocusable(root).map((element) => element.id)).toEqual(['a']);
  });
});

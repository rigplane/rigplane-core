import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createManagedTxGesture, createPttHold, createUnkeyPress } from '../managed-tx-gesture';

function fixture(latchAllowed = true) {
  const mode = { latchAllowed };
  let pending: (() => void) | null = null;
  const commands = { pttOn: vi.fn(), pttOff: vi.fn(), transmitOn: vi.fn(), forceOff: vi.fn() };
  const deps = {
    schedule: vi.fn((callback: () => void) => { pending = callback; return callback; }),
    cancel: vi.fn(() => { pending = null; }),
  };
  const gesture = createManagedTxGesture({
    latched: () => false, transmitAvailable: () => true,
    latchAllowed: () => mode.latchAllowed,
  }, commands, deps);
  return { gesture, commands, mode, deps, flush: () => { const next = pending; pending = null; next?.(); } };
}

describe('managed PTT gesture remote latch permission', () => {
  it('preserves the local double-tap latch and cancels its delayed release', () => {
    const f = fixture();
    f.gesture.down(); f.gesture.up(); f.gesture.down(); f.gesture.up(); f.flush();
    expect(f.commands.transmitOn).toHaveBeenCalledOnce();
    expect(f.commands.pttOff).not.toHaveBeenCalled();
    f.gesture.destroy();
  });

  it('releases each remote tap immediately and never turns rapid taps into a latch', () => {
    const f = fixture(false);
    f.gesture.down(); f.gesture.up();
    expect(f.commands.pttOff).toHaveBeenCalledOnce();
    f.gesture.down(); f.gesture.up(); f.flush();
    expect(f.commands.pttOn).toHaveBeenCalledTimes(2);
    expect(f.commands.pttOff).toHaveBeenCalledTimes(2);
    expect(f.commands.transmitOn).not.toHaveBeenCalled();
    expect(f.deps.schedule).not.toHaveBeenCalled();
    f.gesture.destroy();
  });

  it('drops a pending local latch when permission changes and requires a fresh press', () => {
    const f = fixture();
    f.gesture.down(); f.gesture.up();
    f.mode.latchAllowed = false;
    f.gesture.down(); f.gesture.up(); f.flush();
    expect(f.commands.transmitOn).not.toHaveBeenCalled();
    expect(f.commands.pttOn).toHaveBeenCalledOnce();
    expect(f.commands.pttOff).toHaveBeenCalledOnce();
    f.gesture.down(); f.gesture.up();
    expect(f.commands.pttOn).toHaveBeenCalledTimes(2);
    expect(f.commands.pttOff).toHaveBeenCalledTimes(2);
    f.gesture.destroy();
  });
  it('a normal double tap still latches', () => {
    const f = fixture();
    f.commands.pttOn.mockReturnValue(true);
    f.gesture.down(); f.gesture.up(); f.gesture.down(); f.gesture.up(); f.flush();
    expect(f.commands.transmitOn).toHaveBeenCalledOnce();
    expect(f.commands.pttOff).not.toHaveBeenCalled();
    f.gesture.destroy();
  });

  it('a refused press alone sends no pttOff and opens no window', () => {
    const f = fixture();
    f.commands.pttOn.mockReturnValue(false);
    f.gesture.down(); f.gesture.up();
    expect(f.deps.schedule).not.toHaveBeenCalled();
    expect(f.commands.pttOff).not.toHaveBeenCalled();
    f.gesture.destroy();
  });

  it('refused tap followed within 300 ms by an accepted tap sends pttOn, pttOn, pttOff and never transmitOn', () => {
    const order: string[] = [];
    let pending: (() => void) | null = null;
    let calls = 0;
    const commands = {
      pttOn: vi.fn(() => { order.push('pttOn'); return ++calls > 1; }),
      pttOff: vi.fn(() => { order.push('pttOff'); }),
      transmitOn: vi.fn(() => { order.push('transmitOn'); }),
      forceOff: vi.fn(() => { order.push('forceOff'); }),
    };
    const gesture = createManagedTxGesture(
      { latched: () => false, transmitAvailable: () => true, latchAllowed: () => true },
      commands,
      {
        schedule: vi.fn((callback: () => void) => { pending = callback; return callback; }),
        cancel: vi.fn(() => { pending = null; }),
      },
    );
    gesture.down(); gesture.up();
    gesture.down(); gesture.up();
    expect(order).toEqual(['pttOn', 'pttOn']);
    const flush = pending as (() => void) | null;
    pending = null;
    flush?.();
    expect(order).toEqual(['pttOn', 'pttOn', 'pttOff']);
    expect(commands.transmitOn).not.toHaveBeenCalled();
    gesture.destroy();
  });
});

describe('managed PTT gesture release cause (MOR-3753)', () => {
  it('a user release stays explicit', () => {
    const f = fixture(false);
    f.gesture.down(); f.gesture.up();
    expect(f.commands.pttOff.mock.calls).toEqual([[]]);
    f.gesture.destroy();
    expect(f.commands.pttOff.mock.calls).toEqual([[]]);
  });

  it('aborting a press or pending release releases automatically and leaves the gesture usable', () => {
    const f = fixture();
    f.gesture.down();
    f.gesture.abort();
    expect(f.commands.pttOff.mock.calls).toEqual([[{ automatic: true }]]);
    f.gesture.down(); f.gesture.up();
    f.gesture.abort();
    f.flush();
    expect(f.commands.pttOn).toHaveBeenCalledTimes(2);
    expect(f.commands.pttOff.mock.calls).toEqual([[{ automatic: true }], [{ automatic: true }]]);
    f.gesture.abort();
    expect(f.commands.pttOff).toHaveBeenCalledTimes(2);
    f.gesture.destroy();
  });

  it('the delayed user release at the end of the double-tap window stays explicit', () => {
    const f = fixture();
    f.gesture.down(); f.gesture.up();
    f.flush();
    expect(f.commands.pttOff.mock.calls).toEqual([[]]);
    f.gesture.destroy();
  });

  it('destroying an active press releases automatically', () => {
    const f = fixture();
    f.gesture.down();
    f.gesture.destroy();
    expect(f.commands.pttOff.mock.calls).toEqual([[{ automatic: true }]]);
  });

  it('destroying a pending delayed release releases automatically and fires nothing later', () => {
    const f = fixture();
    f.gesture.down(); f.gesture.up();
    f.gesture.destroy();
    expect(f.commands.pttOff.mock.calls).toEqual([[{ automatic: true }]]);
    f.flush();
    expect(f.commands.pttOff).toHaveBeenCalledOnce();
  });

  it('destroying without a press or pending release releases nothing', () => {
    const f = fixture();
    f.gesture.destroy();
    expect(f.commands.pttOff).not.toHaveBeenCalled();
  });
});

describe('managed PTT gesture slow second tap by event time (MOR-5766)', () => {
  function timedFixture() {
    let isLatched = false;
    const order: string[] = [];
    const commands = {
      pttOn: vi.fn(() => { order.push('pttOn'); return true; }),
      pttOff: vi.fn(() => { order.push('pttOff'); }),
      transmitOn: vi.fn(() => { order.push('transmitOn'); }),
      forceOff: vi.fn(() => { order.push('forceOff'); }),
    };
    let pending: (() => void) | null = null;
    const gesture = createManagedTxGesture(
      { latched: () => isLatched, transmitAvailable: () => true, latchAllowed: () => true },
      commands,
      {
        schedule: vi.fn((callback: () => void) => { pending = callback; return callback; }),
        cancel: vi.fn(() => { pending = null; }),
      },
    );
    return {
      gesture, commands, order,
      setLatched: (value: boolean) => { isLatched = value; },
      flush: () => { const next = pending; pending = null; next?.(); },
    };
  }

  it.each([300, 500])('gap of %i ms with the timer pending: pttOff, then pttOn, no latch', (gap) => {
    const f = timedFixture();
    f.gesture.down();
    f.gesture.up(1000);
    f.gesture.down(1000 + gap);
    expect(f.order).toEqual(['pttOn', 'pttOff', 'pttOn']);
    expect(f.commands.transmitOn).not.toHaveBeenCalled();
    expect(f.commands.forceOff).not.toHaveBeenCalled();
    // The new hold still ends with the finger.
    f.gesture.up();
    f.flush();
    expect(f.order).toEqual(['pttOn', 'pttOff', 'pttOn', 'pttOff']);
    f.gesture.destroy();
  });

  it('gap of 300 ms or more while latched: pttOff, then forceOff', () => {
    const f = timedFixture();
    f.gesture.down();
    f.gesture.up(1000);
    f.setLatched(true);
    f.gesture.down(1500);
    expect(f.order).toEqual(['pttOn', 'pttOff', 'forceOff']);
    expect(f.commands.pttOn).toHaveBeenCalledOnce();
    expect(f.commands.transmitOn).not.toHaveBeenCalled();
    f.gesture.destroy();
  });

  it('gap of 299 ms: a real double tap, transmitOn as today', () => {
    const f = timedFixture();
    f.gesture.down();
    f.gesture.up(1000);
    f.gesture.down(1299);
    expect(f.order).toEqual(['pttOn', 'transmitOn']);
    f.gesture.up();
    f.flush();
    expect(f.order).toEqual(['pttOn', 'transmitOn']);
    f.gesture.destroy();
  });

  it('no event time: a pending release reads as a double tap, as today', () => {
    const f = timedFixture();
    f.gesture.down();
    f.gesture.up();
    f.gesture.down();
    expect(f.order).toEqual(['pttOn', 'transmitOn']);
    f.gesture.destroy();
  });

  it('release time but no press time: a pending release reads as a double tap, as today', () => {
    const f = timedFixture();
    f.gesture.down();
    f.gesture.up(1000);
    f.gesture.down();
    expect(f.order).toEqual(['pttOn', 'transmitOn']);
    f.gesture.destroy();
  });

  it('press time but no release time: a pending release reads as a double tap, as today', () => {
    const f = timedFixture();
    f.gesture.down();
    f.gesture.up();
    f.gesture.down(1500);
    expect(f.order).toEqual(['pttOn', 'transmitOn']);
    f.gesture.destroy();
  });

  it('a press after the fired timer is fresh even with a far event time', () => {
    const f = timedFixture();
    f.gesture.down();
    f.gesture.up(1000);
    f.flush();
    f.gesture.down(5000);
    expect(f.order).toEqual(['pttOn', 'pttOff', 'pttOn']);
    expect(f.commands.transmitOn).not.toHaveBeenCalled();
    f.gesture.destroy();
  });
});

describe('shared PTT hold (MOR-3817)', () => {
  let nodes: HTMLElement[] = [];
  let holds: ReturnType<typeof createPttHold>[] = [];
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    for (const hold of holds) hold.destroy();
    for (const node of nodes) node.remove();
    nodes = []; holds = [];
    Reflect.deleteProperty(document, 'visibilityState');
    vi.useRealTimers();
  });

  function setup(guard: (() => { delayMs: number; moveCancelPx: number } | null) | undefined = undefined) {
    const target = { press: vi.fn(), release: vi.fn(), abort: vi.fn() };
    const hold = createPttHold(target);
    holds.push(hold);
    const mountButton = () => {
      const node = document.createElement('button');
      document.body.appendChild(node);
      nodes.push(node);
      const action = hold.attach(node, guard ? { guard } : undefined);
      return { node, detach: () => { action.destroy(); node.remove(); } };
    };
    return { target, hold, mountButton };
  }
  const pointer = (el: EventTarget, type: string, init: PointerEventInit = {}) =>
    el.dispatchEvent(new PointerEvent(type, { bubbles: true, pointerId: 1, button: 0, ...init }));
  const key = (el: EventTarget, type: string, init: KeyboardEventInit = {}) =>
    el.dispatchEvent(new KeyboardEvent(type, { bubbles: true, key: ' ', ...init }));

  it('blocks browser panning on every attached button', () => {
    const { mountButton } = setup();
    expect(mountButton().node.style.touchAction).toBe('none');
  });

  it('presses on pointerdown and releases on the pointerup of that pointer, wherever it lands', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    pointer(node, 'pointerdown');
    expect(target.press).toHaveBeenCalledOnce();
    pointer(document.body, 'pointerup', { pointerId: 2 });
    expect(target.release).not.toHaveBeenCalled();
    pointer(document.body, 'pointerup');
    expect(target.release).toHaveBeenCalledOnce();
    pointer(document.body, 'pointerup');
    expect(target.release).toHaveBeenCalledOnce();
  });

  it('releases on pointercancel of the captured pointer only', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    pointer(node, 'pointerdown');
    pointer(node, 'pointercancel', { pointerId: 2 });
    expect(target.release).not.toHaveBeenCalled();
    pointer(node, 'pointercancel');
    expect(target.release).toHaveBeenCalledOnce();
  });

  it('keeps a pointer hold through pointerleave, lost capture, element blur and finger travel', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    pointer(node, 'pointerdown');
    pointer(node, 'pointermove', { clientX: 200, clientY: 200 });
    pointer(node, 'pointerleave');
    pointer(node, 'lostpointercapture');
    node.dispatchEvent(new FocusEvent('blur'));
    expect(target.release).not.toHaveBeenCalled();
    expect(target.abort).not.toHaveBeenCalled();
  });

  it('survives its button detaching, and the next button neither re-presses nor misses the lift', () => {
    const { target, mountButton } = setup();
    const first = mountButton();
    pointer(first.node, 'pointerdown');
    first.detach();
    const second = mountButton();
    pointer(second.node, 'pointerdown', { pointerId: 2 });
    expect(target.press).toHaveBeenCalledOnce();
    expect(target.release).not.toHaveBeenCalled();
    pointer(second.node, 'pointerup');
    expect(target.release).toHaveBeenCalledOnce();
  });

  it.each([
    ['the page is hidden', () => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
    }],
    ['the window loses focus', () => window.dispatchEvent(new Event('blur'))],
  ] as const)('aborts a hold when %s', (_name, loseThePage) => {
    const { target, mountButton } = setup();
    pointer(mountButton().node, 'pointerdown');
    loseThePage();
    expect(target.abort).toHaveBeenCalledOnce();
    pointer(document.body, 'pointerup');
    expect(target.release).not.toHaveBeenCalled();
  });

  it.each([
    ['the page is hidden', () => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
    }],
    ['the window loses focus', () => window.dispatchEvent(new Event('blur'))],
  ] as const)('forwards an abort when %s with no hold, or a hold still inside its guard', (_name, loseThePage) => {
    const { target, mountButton } = setup(() => ({ delayMs: 50, moveCancelPx: 8 }));
    const { node } = mountButton();
    loseThePage();
    expect(target.abort).toHaveBeenCalledOnce();
    pointer(node, 'pointerdown');
    loseThePage();
    vi.advanceTimersByTime(100);
    expect(target.abort).toHaveBeenCalledTimes(2);
    expect(target.press).not.toHaveBeenCalled();
  });

  it('stops forwarding page loss after destroy', () => {
    const { target, hold } = setup();
    hold.destroy();
    window.dispatchEvent(new Event('blur'));
    expect(target.abort).not.toHaveBeenCalled();
  });

  it('a visible-again visibilitychange does not end the hold', () => {
    const { target, mountButton } = setup();
    pointer(mountButton().node, 'pointerdown');
    document.dispatchEvent(new Event('visibilitychange'));
    expect(target.abort).not.toHaveBeenCalled();
  });

  it('ignores a non-primary button', () => {
    const { target, mountButton } = setup();
    pointer(mountButton().node, 'pointerdown', { button: 2 });
    expect(target.press).not.toHaveBeenCalled();
  });

  it('guard: a lift before the delay never presses', () => {
    const { target, mountButton } = setup(() => ({ delayMs: 50, moveCancelPx: 8 }));
    const { node } = mountButton();
    pointer(node, 'pointerdown');
    vi.advanceTimersByTime(49);
    pointer(node, 'pointerup');
    vi.advanceTimersByTime(100);
    expect(target.press).not.toHaveBeenCalled();
    expect(target.release).not.toHaveBeenCalled();
  });

  it('guard: moving past the limit before the delay drops the press; moving after it does not', () => {
    const { target, mountButton } = setup(() => ({ delayMs: 50, moveCancelPx: 8 }));
    const { node } = mountButton();
    pointer(node, 'pointerdown');
    pointer(node, 'pointermove', { clientX: 9 });
    vi.advanceTimersByTime(100);
    pointer(node, 'pointerup');
    expect(target.press).not.toHaveBeenCalled();
    expect(target.release).not.toHaveBeenCalled();

    pointer(node, 'pointerdown');
    vi.advanceTimersByTime(50);
    pointer(node, 'pointermove', { clientX: 100 });
    expect(target.press).toHaveBeenCalledOnce();
    expect(target.release).not.toHaveBeenCalled();
    pointer(document.body, 'pointerup', { clientX: 100 });
    expect(target.release).toHaveBeenCalledOnce();
  });

  it('guard returning null presses at once', () => {
    const { target, mountButton } = setup(() => null);
    pointer(mountButton().node, 'pointerdown');
    expect(target.press).toHaveBeenCalledOnce();
  });

  it('keyboard: press on key down, ignore repeats, release on key up', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    key(node, 'keydown');
    key(node, 'keydown', { repeat: true });
    expect(target.press).toHaveBeenCalledOnce();
    key(node, 'keyup');
    expect(target.release).toHaveBeenCalledOnce();
    key(node, 'keydown', { key: 'a' });
    expect(target.press).toHaveBeenCalledOnce();
  });

  it('keyboard: a key hold releases when its button loses focus', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    key(node, 'keydown');
    node.dispatchEvent(new FocusEvent('blur'));
    expect(target.release).toHaveBeenCalledOnce();
  });

  it('keyboard: a key hold aborts, not releases, when its button detaches', () => {
    const { target, mountButton } = setup();
    const button = mountButton();
    key(button.node, 'keydown');
    button.detach();
    expect(target.abort).toHaveBeenCalledOnce();
    expect(target.release).not.toHaveBeenCalled();
  });

  it('abort cancels a press still inside its guard and leaves the hold usable', () => {
    const { target, hold, mountButton } = setup(() => ({ delayMs: 50, moveCancelPx: 8 }));
    const { node } = mountButton();
    pointer(node, 'pointerdown');
    vi.advanceTimersByTime(20);
    hold.abort();
    vi.advanceTimersByTime(100);
    expect(target.press).not.toHaveBeenCalled();
    expect(target.abort).not.toHaveBeenCalled();
    pointer(node, 'pointerdown', { pointerId: 2 });
    vi.advanceTimersByTime(50);
    expect(target.press).toHaveBeenCalledOnce();
  });

  it('abort ends an engaged hold as abort and ignores that pointer\'s later lift', () => {
    const { target, hold, mountButton } = setup();
    pointer(mountButton().node, 'pointerdown');
    hold.abort();
    pointer(document.body, 'pointerup');
    expect(target.abort).toHaveBeenCalledOnce();
    expect(target.release).not.toHaveBeenCalled();
  });

  it('destroy aborts an engaged hold, then ignores further input', () => {
    const { target, hold, mountButton } = setup();
    const { node } = mountButton();
    pointer(node, 'pointerdown');
    hold.destroy();
    expect(target.abort).toHaveBeenCalledOnce();
    pointer(document.body, 'pointerup');
    pointer(node, 'pointerdown', { pointerId: 3 });
    expect(target.release).not.toHaveBeenCalled();
    expect(target.press).toHaveBeenCalledOnce();
  });
});

describe('shared UNKEY press', () => {
  let nodes: HTMLElement[] = [];
  let presses: ReturnType<typeof createUnkeyPress>[] = [];
  afterEach(() => {
    for (const press of presses) press.destroy();
    for (const node of nodes) node.remove();
    nodes = [];
    presses = [];
  });

  function setup() {
    const target = { stop: vi.fn() };
    const press = createUnkeyPress(target);
    presses.push(press);
    const mountButton = () => {
      const node = document.createElement('button');
      document.body.appendChild(node);
      nodes.push(node);
      const action = press.attach(node);
      return { node, detach: () => { action.destroy(); node.remove(); } };
    };
    const mountPlain = () => {
      const node = document.createElement('button');
      document.body.appendChild(node);
      nodes.push(node);
      return node;
    };
    return { target, press, mountButton, mountPlain };
  }

  const down = (el: EventTarget, init: PointerEventInit = {}) =>
    el.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerId: 1, button: 0, ...init }));
  const up = (el: EventTarget, init: PointerEventInit = {}) =>
    el.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 1, button: 0, ...init }));
  // A real tap or mouse click carries detail > 0; Enter, Space and `click()` carry 0.
  const tapClick = (el: EventTarget) =>
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, button: 0, detail: 1 }));
  // Chrome reports the finger-lift click on a swapped-in button as detail 0 with a pointer type.
  const fingerLiftClick = (el: EventTarget, pointerType = 'touch') => {
    const event = new MouseEvent('click', { bubbles: true, button: 0, detail: 0 });
    Object.defineProperty(event, 'pointerType', { value: pointerType });
    el.dispatchEvent(event);
  };

  it('stops on the way down, and the tap click stops nothing more', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    down(node);
    expect(target.stop).toHaveBeenCalledOnce();
    up(node);
    tapClick(node);
    expect(target.stop).toHaveBeenCalledOnce();
  });

  it('a press stopped on the way down stays stopped when the button is gone before release', () => {
    const { target, mountButton } = setup();
    const { node, detach } = mountButton();
    down(node);
    expect(target.stop).toHaveBeenCalledOnce();
    detach();
    up(document);
    expect(target.stop).toHaveBeenCalledOnce();
  });

  it('ignores the tap click of a press that landed elsewhere, even when the button mounted later', () => {
    const { target, mountButton, mountPlain } = setup();
    down(mountPlain());
    const { node } = mountButton();
    tapClick(node);
    expect(target.stop).not.toHaveBeenCalled();
  });

  it('a keyboard click after that foreign press still stops', () => {
    const { target, mountButton, mountPlain } = setup();
    down(mountPlain());
    const { node } = mountButton();
    tapClick(node);
    expect(target.stop).not.toHaveBeenCalled();
    node.click();
    expect(target.stop).toHaveBeenCalledOnce();
  });

  it('a pointer-caused click with no press at all still stops', () => {
    const { target, mountButton } = setup();
    tapClick(mountButton().node);
    expect(target.stop).toHaveBeenCalledOnce();
  });

  it('ignores the finger-lift click with detail 0 on a swapped-in button', () => {
    const { target, mountButton, mountPlain } = setup();
    down(mountPlain());
    const { node } = mountButton();
    fingerLiftClick(node);
    expect(target.stop).not.toHaveBeenCalled();
  });

  it('stops once when its own finger-lift click carries detail 0', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    down(node);
    expect(target.stop).toHaveBeenCalledOnce();
    fingerLiftClick(node);
    expect(target.stop).toHaveBeenCalledOnce();
  });

  it('a keyboard click with detail 0 and no pointer type still stops after a foreign press', () => {
    const { target, mountButton, mountPlain } = setup();
    down(mountPlain());
    const { node } = mountButton();
    fingerLiftClick(node, '');
    expect(target.stop).toHaveBeenCalledOnce();
  });

  it('a press that ended with its own click elsewhere owns no later click', () => {
    const { target, mountButton, mountPlain } = setup();
    const plain = mountPlain();
    down(plain);
    tapClick(plain);
    tapClick(mountButton().node);
    expect(target.stop).toHaveBeenCalledOnce();
  });

  it('a secondary button never stops', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    down(node, { button: 2, pointerId: 2 });
    up(node, { button: 2, pointerId: 2 });
    node.dispatchEvent(new MouseEvent('click', { bubbles: true, button: 2 }));
    expect(target.stop).not.toHaveBeenCalled();
  });

  it('two presses in a row stop twice', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    down(node);
    down(node, { pointerId: 2 });
    expect(target.stop).toHaveBeenCalledTimes(2);
  });
});

describe('shared UNKEY press ownership window (MOR-5766)', () => {
  let nodes: HTMLElement[] = [];
  let presses: ReturnType<typeof createUnkeyPress>[] = [];
  let now = 1000;
  let nowSpy: ReturnType<typeof vi.spyOn> | null = null;
  beforeEach(() => {
    now = 1000;
    nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => now);
  });
  afterEach(() => {
    nowSpy?.mockRestore();
    nowSpy = null;
    for (const press of presses) press.destroy();
    for (const node of nodes) node.remove();
    nodes = [];
    presses = [];
  });

  function setup() {
    const target = { stop: vi.fn() };
    const press = createUnkeyPress(target);
    presses.push(press);
    const mountButton = () => {
      const node = document.createElement('button');
      document.body.appendChild(node);
      nodes.push(node);
      const action = press.attach(node);
      return { node, detach: () => { action.destroy(); node.remove(); } };
    };
    const mountPlain = () => {
      const node = document.createElement('button');
      document.body.appendChild(node);
      nodes.push(node);
      return node;
    };
    return { target, press, mountButton, mountPlain };
  }

  const down = (el: EventTarget, init: PointerEventInit = {}) =>
    el.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerId: 1, button: 0, ...init }));
  const up = (el: EventTarget, init: PointerEventInit = {}) =>
    el.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 1, button: 0, ...init }));
  // A VoiceOver click on iOS: no pointerdown before it, detail 1.
  const voiceClick = (el: EventTarget) =>
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, button: 0, detail: 1 }));

  it('a press elsewhere with no click owns no click after the window: a detail-1 click stops', () => {
    const { target, mountButton, mountPlain } = setup();
    const plain = mountPlain();
    down(plain);
    up(plain);
    now += 600;
    voiceClick(mountButton().node);
    expect(target.stop).toHaveBeenCalledOnce();
  });

  it('a press elsewhere with no click still owns a click within the window', () => {
    const { target, mountButton, mountPlain } = setup();
    const plain = mountPlain();
    down(plain);
    up(plain);
    now += 300;
    voiceClick(mountButton().node);
    expect(target.stop).not.toHaveBeenCalled();
  });

  it('an own press dragged off owns no click after the window: one more stop', () => {
    const { target, mountButton } = setup();
    const { node } = mountButton();
    down(node);
    expect(target.stop).toHaveBeenCalledOnce();
    up(document.body);
    now += 600;
    voiceClick(node);
    expect(target.stop).toHaveBeenCalledTimes(2);
  });
});

describe('slow second tap through the real createPttHold (MOR-5766)', () => {
  let nodes: HTMLElement[] = [];
  let holds: ReturnType<typeof createPttHold>[] = [];
  let gestures: ReturnType<typeof createManagedTxGesture>[] = [];
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    for (const hold of holds) hold.destroy();
    for (const gesture of gestures) gesture.destroy();
    for (const node of nodes) node.remove();
    nodes = []; holds = []; gestures = [];
    vi.useRealTimers();
  });

  function setup(guard?: () => { delayMs: number; moveCancelPx: number } | null) {
    let isLatched = false;
    const order: string[] = [];
    const commands = {
      pttOn: vi.fn(() => { order.push('pttOn'); return true; }),
      pttOff: vi.fn(() => { order.push('pttOff'); }),
      transmitOn: vi.fn(() => { order.push('transmitOn'); }),
      forceOff: vi.fn(() => { order.push('forceOff'); }),
    };
    const gesture = createManagedTxGesture(
      { latched: () => isLatched, transmitAvailable: () => true, latchAllowed: () => true },
      commands,
      {
        schedule: (callback: () => void, ms: number) => setTimeout(callback, ms),
        cancel: (handle: unknown) => clearTimeout(handle as ReturnType<typeof setTimeout>),
      },
    );
    gestures.push(gesture);
    const hold = createPttHold({
      press: (at?: number) => gesture.down(at),
      release: (at?: number) => gesture.up(at),
      abort: () => gesture.abort(),
    });
    holds.push(hold);
    const node = document.createElement('button');
    document.body.appendChild(node);
    nodes.push(node);
    hold.attach(node, guard ? { guard } : undefined);
    return { order, commands, node, setLatched: (value: boolean) => { isLatched = value; } };
  }

  const pointerAt = (el: EventTarget, type: string, timeStamp: number, init: PointerEventInit = {}) => {
    const event = new PointerEvent(type, { bubbles: true, pointerId: 1, button: 0, ...init });
    Object.defineProperty(event, 'timeStamp', { value: timeStamp });
    el.dispatchEvent(event);
  };
  const keyAt = (el: EventTarget, type: string, timeStamp: number, init: KeyboardEventInit = {}) => {
    const event = new KeyboardEvent(type, { bubbles: true, key: ' ', ...init });
    Object.defineProperty(event, 'timeStamp', { value: timeStamp });
    el.dispatchEvent(event);
  };

  it('pointer: a 300 ms gap with the timer unfired ends the old hold and starts a fresh one', () => {
    const { order, commands, node } = setup();
    pointerAt(node, 'pointerdown', 1000);
    pointerAt(document.body, 'pointerup', 1200);
    pointerAt(node, 'pointerdown', 1500);
    expect(order).toEqual(['pttOn', 'pttOff', 'pttOn']);
    expect(commands.transmitOn).not.toHaveBeenCalled();
    pointerAt(document.body, 'pointerup', 1600);
    vi.advanceTimersByTime(300);
    expect(order).toEqual(['pttOn', 'pttOff', 'pttOn', 'pttOff']);
  });

  it('pointer: a 299 ms gap is a real double tap, as today', () => {
    const { order, commands, node } = setup();
    pointerAt(node, 'pointerdown', 1000);
    pointerAt(document.body, 'pointerup', 1200);
    pointerAt(node, 'pointerdown', 1499);
    expect(order).toEqual(['pttOn', 'transmitOn']);
    expect(commands.pttOff).not.toHaveBeenCalled();
  });

  it("guard: the press time is the pointerdown's, not the engagement's", () => {
    const { order, node } = setup(() => ({ delayMs: 50, moveCancelPx: 8 }));
    pointerAt(node, 'pointerdown', 1000);
    vi.advanceTimersByTime(50);
    pointerAt(document.body, 'pointerup', 1400);
    pointerAt(node, 'pointerdown', 1700);
    vi.advanceTimersByTime(50);
    expect(order).toEqual(['pttOn', 'pttOff', 'pttOn']);
  });

  it('keyboard: a 300 ms gap by key event time ends the old hold and starts a fresh one', () => {
    const { order, commands, node } = setup();
    keyAt(node, 'keydown', 1000);
    keyAt(node, 'keyup', 1200);
    keyAt(node, 'keydown', 1500);
    expect(order).toEqual(['pttOn', 'pttOff', 'pttOn']);
    expect(commands.transmitOn).not.toHaveBeenCalled();
    keyAt(node, 'keyup', 1600);
    vi.advanceTimersByTime(300);
    expect(order).toEqual(['pttOn', 'pttOff', 'pttOn', 'pttOff']);
  });

  it('keyboard: a 299 ms gap is a real double tap, as today', () => {
    const { order, node } = setup();
    keyAt(node, 'keydown', 1000);
    keyAt(node, 'keyup', 1200);
    keyAt(node, 'keydown', 1499);
    expect(order).toEqual(['pttOn', 'transmitOn']);
  });

  it('keyboard: a 500 ms gap ends the old hold and starts a fresh one', () => {
    const { order, commands, node } = setup();
    keyAt(node, 'keydown', 1000);
    keyAt(node, 'keyup', 1200);
    keyAt(node, 'keydown', 1700);
    expect(order).toEqual(['pttOn', 'pttOff', 'pttOn']);
    expect(commands.transmitOn).not.toHaveBeenCalled();
  });

  it('keyboard: a slow second tap while latched ends the release, then forces off', () => {
    const { order, commands, node, setLatched } = setup();
    keyAt(node, 'keydown', 1000);
    keyAt(node, 'keyup', 1200);
    setLatched(true);
    keyAt(node, 'keydown', 1500);
    expect(order).toEqual(['pttOn', 'pttOff', 'forceOff']);
    expect(commands.transmitOn).not.toHaveBeenCalled();
  });
});

/**
 * SpectrumPanel pure logic tests: frame parsing edge cases, frequency formatting,
 * scale ticks, drag rate limiting, scope mode classification, click-to-tune.
 */
import { describe, it, expect } from 'vitest';
import {
  advanceWheel,
  freqTickDecimals,
  getDragInterval,
  idleWheel,
  isRadioOwnedWindowScope,
  freqFromPixel,
  nativeWidthFromSpanChoice,
  wheelPacket,
} from '../spectrum-logic';
import { isSpanApplicable } from '../spectrum-toolbar-logic';
import fixture from '../../../../../contracts/scope-mode-families.json';

describe('Panorama wheel sequences', () => {
  const input = {
    timeStamp: 0, deltaMode: 0, deltaX: 0, deltaY: -100, shiftKey: false,
    ctrlKey: false, altKey: false, metaKey: false, defaultPrevented: false,
  };

  function sequence() {
    let state = idleWheel;
    return (timeStamp: number, deltaX: number, deltaY: number, deltaMode = 0, momentum?: boolean) => {
      const packet = wheelPacket({ ...input, timeStamp, deltaMode, deltaX, deltaY, momentum });
      if (!packet) throw new Error('Expected a valid wheel packet');
      state = advanceWheel(state, packet);
      return state.step;
    };
  }

  it.each([
    [-4.000244, 0], [-0.1, 1], [-33.33, 0], [-100, 0], [-1, 2],
  ])('steps once for a notch of %f in mode %i', (deltaY, mode) => {
    const wheel = sequence();
    expect(wheel(0, 0, deltaY, mode)).toBe(1);
    expect(wheel(100, 0, -deltaY, mode)).toBe(-1);
  });

  it('steps twice for two slow notches 100 ms apart', () => {
    const wheel = sequence();
    expect([wheel(0, 0, -4.000244), wheel(100, 0, -4.000244)]).toEqual([1, 1]);
  });

  it.each([
    { flick: 'hard', pixels: [80, 64, 51, 41, 33, 26, 21, 17, 13, 11, 9, 7, 5, 4, 4, 3, 2, 2, 1, 1], leaks: 3 },
    { flick: 'gentle', pixels: [12, 11, 10, 9, 8, 7, 6, 5, 5, 4, 4, 3, 3, 2, 2, 2, 1, 1], leaks: 1 },
    { flick: 'subthreshold', pixels: [10, 9, 8, 7, 6, 5, 4, 3, 2, 1], leaks: 0 },
  ])('limits a $flick flick to $leaks steps before the cut', ({ pixels, leaks }) => {
    const wheel = sequence();
    const steps = pixels.map((y, i) => wheel(i * 10, 0, -y));
    expect(steps.slice(0, 3).filter(Boolean)).toHaveLength(leaks);
    expect(steps.slice(3).every(step => step === 0)).toBe(true);
  });

  it('ignores flagged momentum during the probe and between deliberate steps', () => {
    const wheel = sequence();
    expect([20, 12, 11, 1, 20, 12, 100, 11, 1].map((y, i) =>
      wheel(i * 10, 0, y, 0, [1, 5, 6].includes(i)))).toEqual([0, 0, 0, -1, 0, 0, 0, 0, -1]);
  });

  it('trusts an explicit false even on a shrinking run', () => {
    const wheel = sequence();
    expect([64, 56, 48, 40, 32].map((y, i) => wheel(i * 10, 0, y, 0, false)))
      .toEqual([-1, -1, -1, -1, -1]);
  });

  it('resumes on any growth, reversal or fresh gesture after a tail', () => {
    const wheel = sequence();
    expect([48, 44, 40, 36, 37, 39, 38, 35, 28, -28, -4].map((y, i) => wheel(i * 10, 0, y)))
      .toEqual([-1, -1, -1, 0, -1, -1, -1, -1, 0, 0, 1]);
    expect([64, 56, 48, 40].map((y, i) => wheel(110 + i * 10, 0, y))).toEqual([-1, -1, -1, 0]);
    expect(wheel(390, 0, 32)).toBe(-1);
  });

  it('keeps stepping through a long scroll that jitters between 6 and 8 px', () => {
    const wheel = sequence();
    const steps = Array.from({ length: 40 }, (_, i) => wheel(i * 10, 0, -(i === 0 ? 8 : i % 2 ? 6 : 7)));
    expect(steps.filter(Boolean)).toHaveLength(8);
  });

  it('resumes when the fingers speed up by 1 px per packet after a tail', () => {
    const wheel = sequence();
    expect([48, 44, 40, 36].map((y, i) => wheel(i * 10, 0, y))).toEqual([-1, -1, -1, 0]);
    expect([20, 21, 22, 23].map((y, i) => wheel(40 + i * 10, 0, y))).toEqual([0, 0, -1, 0]);
  });

  it('keeps stepping through a long slow scroll with 1 px jitter', () => {
    const wheel = sequence();
    for (let i = 0; i < 100; i++) {
      expect(wheel(i * 10, 0, -(i % 2 ? 3 : 4))).toBe(i % 10 === 8 ? 1 : 0);
    }
  });

  it.each([
    { mode: 0, deltas: [100, 100, 100, 100, 100] },
    { mode: 0, deltas: [5, 4, 3, 2, 1].map(n => n * 4.000244) },
    { mode: 1, deltas: [5, 4, 3, 2, 1] },
    { mode: 2, deltas: [5, 4, 3, 2, 1] },
  ])('keeps each mouse notch in mode $mode for $deltas', ({ mode, deltas }) => {
    const wheel = sequence();
    expect(deltas.map((y, i) => wheel(i * 10, 0, -y, mode))).toEqual([1, 1, 1, 1, 1]);
  });

  it('allows a flagged horizontal packet to lock the axis', () => {
    const wheel = sequence();
    expect(wheel(0, 20, 0, 0, true)).toBe(0);
    expect(wheel(10, 0, -100, 0, false)).toBe(0);
  });

  it('steps once for six 8 px packets with two small diagonal packets', () => {
    const wheel = sequence();
    expect([2, 8, 8, 8, 2, 8, 8, 8].map((y, i) => wheel(i * 10, y === 2 ? 1 : 0, -y)))
      .toEqual([0, 0, 0, 0, 0, 1, 0, 0]);
  });

  it('ignores sideways packets in a vertical sequence and resets residue on reversal', () => {
    const wheel = sequence();
    expect(wheel(0, 0, 32)).toBe(-1);
    expect(wheel(10, 0, 24)).toBe(0);
    expect(wheel(20, 60, 40)).toBe(0);
    expect(wheel(30, 0, -16)).toBe(0);
    expect(wheel(40, 0, -16)).toBe(1);
    expect(wheel(50, 0, -31)).toBe(0);
    expect(wheel(60, 0, -100)).toBe(1);
  });

  it('uses CSS pixels and keeps the horizontal lock until 250 ms of quiet', () => {
    const wheel = sequence();
    expect(wheel(0, 0.15, 0, 1)).toBe(0);
    expect(wheel(249, 0, -100)).toBe(0);
    expect(wheel(499, 0, -100)).toBe(1);
    expect(wheelPacket({ ...input, deltaMode: 2, deltaX: 0.5, deltaY: -1 }))
      .toMatchObject({ x: 400, y: -800 });
  });

  it('does not admit consumed, empty or invalid packets', () => {
    for (const overrides of [{ defaultPrevented: true }, { deltaY: 0 }, { timeStamp: NaN },
      { deltaX: Infinity }, { deltaY: NaN }, { deltaMode: 3 }, { deltaY: Number.MAX_VALUE, deltaMode: 2 }]) {
      expect(wheelPacket({ ...input, ...overrides })).toBeNull();
    }
  });
});

describe('freqTickDecimals', () => {
  it('keeps kHz resolution for wide windows', () => {
    expect(freqTickDecimals(25_000)).toBe(3);
    expect(freqTickDecimals(1000)).toBe(3);
  });
  it('adds decimals so sub-kHz tick spacing stays distinct', () => {
    expect(freqTickDecimals(195.3125)).toBe(4);
    expect(freqTickDecimals(20)).toBe(5);
    expect(freqTickDecimals(0.5)).toBe(6);
  });
});

describe('getDragInterval — adaptive rate limiting', () => {
  it('slow (<= 200 px/s) → 200ms', () => {
    expect(getDragInterval(0)).toBe(200);
    expect(getDragInterval(200)).toBe(200);
  });
  it('medium (201-600 px/s) → 400ms', () => {
    expect(getDragInterval(201)).toBe(400);
    expect(getDragInterval(600)).toBe(400);
  });
  it('fast (> 600 px/s) → 700ms', () => {
    expect(getDragInterval(601)).toBe(700);
    expect(getDragInterval(1000)).toBe(700);
  });
});

describe('isRadioOwnedWindowScope', () => {
  it('CTR=0 is client-centered', () => {
    expect(isRadioOwnedWindowScope(0)).toBe(false);
  });
  it('FIX=1, SCROLL-C=2 and SCROLL-F=3 are radio-owned', () => {
    expect(isRadioOwnedWindowScope(1)).toBe(true);
    expect(isRadioOwnedWindowScope(2)).toBe(true);
    expect(isRadioOwnedWindowScope(3)).toBe(true);
  });
  it('agrees with the shared server fixture', () => {
    const family: readonly number[] = fixture.radio_owned_window_scope_modes;
    for (const mode of [0, 1, 2, 3]) {
      expect(isRadioOwnedWindowScope(mode)).toBe(family.includes(mode));
    }
  });
});

describe('isSpanApplicable', () => {
  it('CTR=0 and SCROLL-C=2 take the span preset, FIX=1 and SCROLL-F=3 the edge number', () => {
    expect(isSpanApplicable(0)).toBe(true);
    expect(isSpanApplicable(2)).toBe(true);
    expect(isSpanApplicable(1)).toBe(false);
    expect(isSpanApplicable(3)).toBe(false);
  });
  it('agrees with the shared server fixture', () => {
    const family: readonly number[] = fixture.span_applicable_scope_modes;
    for (const mode of [0, 1, 2, 3]) {
      expect(isSpanApplicable(mode)).toBe(family.includes(mode));
    }
  });
});

describe('nativeWidthFromSpanChoice (MOR-4451)', () => {
  // span_choices_hz states FULL view widths: the reader returns the published
  // value unchanged — reintroducing a client ×2 breaks this test.
  const viewWidths = [5000, 10000, 20000, 50000, 100000, 200000, 500000, 1000000];
  it('returns the published view width unchanged', () => {
    expect(nativeWidthFromSpanChoice(viewWidths, { status: 'known', value: 5 })).toBe(200000);
    expect(nativeWidthFromSpanChoice(viewWidths, { status: 'known', value: 0 })).toBe(5000);
  });
  it('returns null for unknown/out-of-range/invalid readings', () => {
    expect(nativeWidthFromSpanChoice(viewWidths, { status: 'stale', value: 5 })).toBeNull();
    expect(nativeWidthFromSpanChoice(viewWidths, { status: 'known', value: 8 })).toBeNull();
    expect(nativeWidthFromSpanChoice(viewWidths, { status: 'known', value: -1 })).toBeNull();
    expect(nativeWidthFromSpanChoice([], { status: 'known', value: 0 })).toBeNull();
    expect(nativeWidthFromSpanChoice(undefined, { status: 'known', value: 0 })).toBeNull();
    expect(nativeWidthFromSpanChoice(viewWidths, undefined)).toBeNull();
  });
});

describe('freqFromPixel — click-to-tune calculation', () => {
  it('maps left/center/right to correct frequencies', () => {
    expect(freqFromPixel(0, 0, 1000, 14_000_000, 350_000)).toBe(14_000_000);
    expect(freqFromPixel(500, 0, 1000, 14_000_000, 350_000)).toBe(14_175_000);
    expect(freqFromPixel(1000, 0, 1000, 14_000_000, 350_000)).toBe(14_350_000);
  });
  it('accounts for rect offset', () => {
    expect(freqFromPixel(300, 200, 1000, 14_000_000, 350_000)).toBe(14_035_000);
  });
  it('narrow span → higher resolution per pixel', () => {
    const f1 = freqFromPixel(500, 0, 1000, 14_000_000, 10_000);
    const f2 = freqFromPixel(501, 0, 1000, 14_000_000, 10_000);
    expect(f2 - f1).toBe(10);
  });
});

import { describe, expect, it } from 'vitest';
import { staticAxisRedraws, type PanoramaEvent, type PanoramaWork } from '../../../../tests/e2e/journey/panorama-ready';
import { tuningBurstProblems } from '../../../../tests/e2e/journey/tuning-burst';

const AXIS = ['14.200', '14.210', '14.220', '14.230', '14.240', '14.250', '14.260', '14.270', '14.280', '14.290', '14.300'];
const paint = (t: number, index: number): PanoramaEvent => ({ kind: 'paint', t, text: AXIS[index]! });
/** One axis redraw: 11 label paints inside one task. */
const redraw = (t: number): PanoramaEvent[] => AXIS.map((_, index) => paint(t, index));
const suspend = (t: number): PanoramaEvent => ({ kind: 'passband-state', t, from: 'current', to: 'unknown', reason: 'frame-unavailable' });
const restore = (t: number): PanoramaEvent => ({ kind: 'passband-state', t, from: 'unknown', to: 'current', reason: null });
const stale = (t: number): PanoramaEvent => ({ kind: 'passband-state', t, from: 'current', to: 'stale', reason: null });
const snapshot = (events: PanoramaEvent[], previous: PanoramaWork = { ...work, events: [] }): PanoramaWork => ({
  ...work, static: previous.static + events.filter(event => event.kind === 'paint').length, events: [...previous.events, ...events],
});
const work: PanoramaWork = { raf: 0, rafMs: 0, texture: 0, draw: 0, static: 0, labels: AXIS, events: [] };

describe('static axis redraws attributed to passband-state transitions (MOR-5192)', () => {
  it('explains nothing and finds nothing in an idle window', () => {
    const start = snapshot(redraw(1));
    const end = snapshot([], start);
    expect(staticAxisRedraws(start, end)).toMatchObject({ paints: 0, suspensions: 0, restores: 0, explained: 0, unexplained: [], redraws: [] });
  });
  it('attributes one axis redraw each to a suspension and its restore, paints preceding the attribute record', () => {
    // The labels are painted from a Svelte effect inside the flush that changes the attribute, so
    // the mutation record lands after the paints.
    const start = snapshot([]);
    const end = snapshot([...redraw(100), suspend(100), ...redraw(700), restore(700)], start);
    expect(staticAxisRedraws(start, end)).toMatchObject({ paints: 22, suspensions: 1, restores: 1, explained: 22, unexplained: [] });
  });
  it('attributes them the same way when a transition is recorded before its paints', () => {
    const start = snapshot([]);
    const end = snapshot([suspend(100), ...redraw(116), restore(700), ...redraw(716)], start);
    expect(staticAxisRedraws(start, end)).toMatchObject({ paints: 22, suspensions: 1, restores: 1, explained: 22, unexplained: [] });
  });
  it('counts only the transitions inside the window when a suspension straddles its start or end', () => {
    const start = snapshot([...redraw(1), suspend(1)]);
    const restored = snapshot([...redraw(100), restore(100)], start);
    expect(staticAxisRedraws(start, restored)).toMatchObject({ paints: 11, suspensions: 0, restores: 1, explained: 11, unexplained: [] });
    const open = snapshot([...redraw(100), suspend(100)], snapshot([]));
    expect(staticAxisRedraws(snapshot([]), open)).toMatchObject({ paints: 11, suspensions: 1, restores: 0, explained: 11, unexplained: [] });
  });
  it('reports a redraw no suspension or restore borders', () => {
    const stray = [...redraw(300)];
    const end = snapshot(stray, snapshot([]));
    expect(staticAxisRedraws(snapshot([]), end)).toMatchObject({ paints: 11, suspensions: 0, restores: 0, explained: 0, unexplained: stray });
    // Between two explained cycles a stray redraw is still the one reported.
    const mixed = [...redraw(100), suspend(100), ...redraw(700), restore(700), ...redraw(3000)];
    expect(staticAxisRedraws(snapshot([]), snapshot(mixed))).toMatchObject({
      paints: 33, suspensions: 1, restores: 1, explained: 22, unexplained: redraw(3000),
    });
  });
  it('reports a redraw beside a transition that is neither a suspension nor a restore', () => {
    const events = [...redraw(100), stale(100)];
    expect(staticAxisRedraws(snapshot([]), snapshot(events))).toMatchObject({
      paints: 11, suspensions: 0, restores: 0, explained: 0, unexplained: redraw(100),
      otherTransitions: [{ from: 'current', to: 'stale' }],
    });
  });
  it('reports a burst that is more than one axis redraw', () => {
    const double = [...redraw(100), ...redraw(100)];
    expect(staticAxisRedraws(snapshot([]), snapshot([...double, suspend(100)]))).toMatchObject({
      paints: 22, suspensions: 1, explained: 11, unexplained: double,
    });
  });
  it('does not pass a transition that left the axis unpainted', () => {
    const result = staticAxisRedraws(snapshot([]), snapshot([suspend(100), restore(700), ...redraw(700)]));
    expect(result.explained).toBe(22);
    expect(result.paints).toBe(11);
  });
});

describe('tuning burst contract (MOR-5192)', () => {
  const range = (from: number, count: number) => Array.from({ length: count }, (_, i) => from + (i + 1) * 1000);
  it('accepts twelve single steps', () => {
    expect(tuningBurstProblems(range(14_276_000, 12), 14_276_000)).toEqual([]);
  });
  it('accepts the coalesced CI row (14.277, 14.279, 14.280 … 14.288 MHz)', () => {
    const ci = [14_277_000, 14_279_000, ...range(14_279_000, 9)];
    expect(ci.at(-1)).toBe(14_288_000);
    expect(tuningBurstProblems(ci, 14_276_000)).toEqual([]);
  });
  it('rejects a lost step, an extra step, a non-multiple, a step back and too many writes', () => {
    expect(tuningBurstProblems(range(14_276_000, 11), 14_276_000)).toEqual([
      'the steps sum to 11000 Hz, expected 12000 Hz', 'the last write is 14287000 Hz, expected 14288000 Hz',
    ]);
    expect(tuningBurstProblems(range(14_276_000, 13), 14_276_000)).toEqual([
      '13 writes for 12 presses', 'the steps sum to 13000 Hz, expected 12000 Hz', 'the last write is 14289000 Hz, expected 14288000 Hz',
    ]);
    expect(tuningBurstProblems([14_277_500, ...range(14_277_000, 11)], 14_276_000)).toEqual([
      'write 1 (14277500 Hz) steps 1500 Hz from the previous one: not a positive multiple of the 1000 Hz tuning step',
      'write 2 (14278000 Hz) steps 500 Hz from the previous one: not a positive multiple of the 1000 Hz tuning step',
    ]);
    // +1k, back to the start, then a coalesced +3k and nine +1k: 12 writes, +12 kHz, one step back.
    expect(tuningBurstProblems([14_277_000, 14_276_000, 14_279_000, ...range(14_279_000, 9)], 14_276_000)).toEqual([
      'write 2 (14276000 Hz) steps -1000 Hz from the previous one: not a positive multiple of the 1000 Hz tuning step',
    ]);
    expect(tuningBurstProblems([], 14_276_000)).toEqual([
      'no set_freq write for the burst', 'the steps sum to 0 Hz, expected 12000 Hz', 'the last write is undefined Hz, expected 14288000 Hz',
    ]);
  });
});

/**
 * MOR-4562 — a single-RX A/B radio with no VFO readback (`vfoScheme: 'ab'`,
 * `vfoReadback: 'none'`) must render the selected VFO's frequency / mode /
 * filter, without inventing a slot letter (MOR-988).
 *
 * Fixture: the owner's real G7250 snapshot (see `fixtures/g7250-profile.ts`).
 */
import { describe, expect, it } from 'vitest';
import { toRadioViewModel } from '../radio-view-model-adapter';
import { G7250_CAPABILITIES, G7250_STATE } from './fixtures/g7250-profile';

describe('G7250 snapshot (ab scheme, vfoReadback none)', () => {
  it('is the shape the bug needs: values fresh, no slot ever observed', () => {
    expect(G7250_CAPABILITIES.vfoScheme).toBe('ab');
    expect(G7250_CAPABILITIES.vfoReadback).toBe('none');
    expect(G7250_STATE.fieldStatus?.['main.freqHz']?.observed).toBe(true);
    expect(G7250_STATE.fieldStatus?.['main.activeSlot']?.observed).not.toBe(true);
    expect(G7250_STATE.fieldStatus?.['main.vfoA.freqHz']?.observed).not.toBe(true);
  });

  it('shows the selected VFO readout with no slot letter', () => {
    const view = toRadioViewModel(G7250_STATE, G7250_CAPABILITIES);
    const main = view!.vfos.find((vfo) => vfo.receiver === 'MAIN' && vfo.slot.kind === 'relative'
      && vfo.slot.role === 'selected');
    expect(main).toBeDefined();
    expect(main!.label).toBe('Selected VFO');
    expect(main!.display!.frequencyHz).toMatchObject({ state: 'current', value: G7250_STATE.main!.freqHz });
    expect(main!.display!.mode).toMatchObject({ state: 'current', value: G7250_STATE.main!.mode });
    expect(main!.display!.filter).toMatchObject({ state: 'current' });
    expect(view!.vfos.some((vfo) => vfo.slot.kind === 'slotted')).toBe(false);
  });

  it('never claims an A or B slot while the radio names none', () => {
    const view = toRadioViewModel(G7250_STATE, G7250_CAPABILITIES);
    expect(view!.vfos.every((vfo) => !/\b[AB]$/.test(vfo.label))).toBe(true);
  });

  it('absolute frequency readback does not establish which slot is selected', () => {
    const caps = { ...G7250_CAPABILITIES, vfoReadback: 'absolute' as const };
    const view = toRadioViewModel(G7250_STATE, caps)!;
    expect(view.vfos.every((vfo) => !vfo.isActive)).toBe(true);
  });

  it('publishes B as current after a confirmed selection with absolute slots', () => {
    const caps = { ...G7250_CAPABILITIES, vfoReadback: 'absolute' as const };
    const state = structuredClone(G7250_STATE);
    state.main!.activeSlot = 'B';
    state.main!.freqHz = 14_244_000;
    state.main!.vfoA = { freqHz: 7_278_000, mode: 'LSB', filterNum: 1, dataMode: 0 };
    state.main!.vfoB = { freqHz: 14_244_000, mode: 'LSB', filterNum: 1, dataMode: 0 };
    for (const path of ['main.activeSlot', 'main.vfoA.freqHz', 'main.vfoB.freqHz', 'main.vfoB.mode', 'main.vfoB.filterNum']) {
      state.fieldStatus![path] = { ...state.fieldStatus!['main.freqHz'], storePath: path };
    }
    const view = toRadioViewModel(state, caps)!;
    const active = view.vfos.filter((vfo) => vfo.isActive);
    expect(active).toHaveLength(1);
    expect(active[0].slot).toEqual({ kind: 'slotted', id: 'B' });
    expect(active[0].display!.frequencyHz).toMatchObject({ state: 'current', value: 14_244_000 });
  });
});

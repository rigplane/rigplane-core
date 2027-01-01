/**
 * MOR-7061 — the view model on a receive-only radio (`receiveOnly`).
 *
 * No band/mode/filter choice is offered (empty lists hide the buttons and
 * their groups), while the current band, mode and filter stay readable
 * where they are shown as readings. Without the key the model is unchanged.
 * Every emitted model runs through the real `validateRadioViewModel`.
 */
import { describe, expect, it } from 'vitest';
import type { Capabilities } from '$lib/types/capabilities';
import type { FieldStatus, ServerState } from '$lib/types/state';
import { validateRadioViewModel, type RadioViewModel } from '../../../../semantic/radio-view-model';
import { toRadioViewModel } from '../radio-view-model-adapter';

function caps(overrides: Partial<Capabilities> = {}): Capabilities {
  return {
    model: 'IC-7110', scope: true, audio: true, tx: true,
    capabilities: ['scope', 'audio', 'tx', 'dual_rx', 'filter_width', 'filter_width_readback'],
    receivers: 2, vfoScheme: 'main_sub',
    freqRanges: [
      {
        start: 14000000, end: 14350000, label: 'HF-20',
        bands: [{ name: '20m', start: 14000000, end: 14350000, default: 14200000 }],
      },
    ],
    modes: ['LSB', 'USB', 'CW'], filters: ['FIL1', 'FIL2', 'FIL3'],
    filterConfig: { USB: { defaults: [2400, 1800, 500], fixed: false } },
    audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
    webrtc: { available: false, enabled: false },
    txBands: [], scopeSource: 'hardware', audioFftAvailable: false, ...overrides,
  } as Capabilities;
}

const fresh: FieldStatus = { storePath: 'x', observed: true, freshness: 'fresh', availability: 'available' };

function bareState(): ServerState {
  return {
    active: 'MAIN', split: false, dualWatch: false, ptt: false,
    txTarget: { status: 'known', receiver: 'MAIN', slot: null, frequencyHz: 14195000 },
    main: {
      freqHz: 14195000, mode: 'USB', filter: 1, dataMode: 0, att: 0, preamp: 0,
      nb: false, nr: false, afLevel: 1, rfGain: 1, squelch: 0, sMeter: 0,
    },
    sub: {
      freqHz: 7100000, mode: 'LSB', filter: 2, dataMode: 0, att: 0, preamp: 0,
      nb: false, nr: false, afLevel: 1, rfGain: 1, squelch: 0, sMeter: 0,
    },
    fieldStatus: {
      active: fresh, split: fresh, dualWatch: fresh, txTarget: fresh,
      'main.freqHz': fresh, 'main.mode': fresh, 'main.filter': fresh,
      'sub.freqHz': fresh, 'sub.mode': fresh, 'sub.filter': fresh,
    },
  } as ServerState;
}

function model(state: ServerState | null, capabilities: Capabilities | null): RadioViewModel {
  const view = toRadioViewModel(state, capabilities);
  expect(view).not.toBeNull();
  return validateRadioViewModel(view);
}

describe('receive-only view model (MOR-7061)', () => {
  it('offers band, mode and filter choices without the key', () => {
    const view = model(bareState(), caps());
    expect(view.band?.bandChoices.map((band) => band.name)).toEqual(['20m']);
    expect(view.band?.currentBand.reading).toEqual({ status: 'known', value: '20m' });
    expect(view.band?.tuneMinHz).toBe(14000000);
    expect(view.band?.tuneMaxHz).toBe(14350000);
    expect(view.modeFilter?.modeChoices).toEqual(['LSB', 'USB', 'CW']);
    expect(view.modeFilter?.filterChoices).toEqual(['FIL1', 'FIL2', 'FIL3']);
    expect(view.modeFilter?.currentMode.availability.structural).toBe(true);
    expect(view.modeFilter?.currentFilter.availability.structural).toBe(true);
    expect(view.modeFilter?.activeFilterConfiguration).not.toBeNull();
  });

  it('offers no choices with the key but keeps the readings', () => {
    const view = model(bareState(), caps({ receiveOnly: true }));
    expect(view.band?.bandChoices).toEqual([]);
    expect(view.band?.currentBand.reading).toEqual({ status: 'known', value: '20m' });
    expect(view.band?.receiverBands.main.reading).toEqual({ status: 'known', value: '20m' });
    expect(view.band?.currentBandTx).toBe('denied');
    expect(view.band?.tuneMinHz).toBeNull();
    expect(view.band?.tuneMaxHz).toBeNull();
    expect(view.band?.tuneRanges).toEqual([]);
    expect(view.modeFilter?.modeChoices).toEqual([]);
    expect(view.modeFilter?.filterChoices).toEqual([]);
    expect(view.modeFilter?.currentMode.availability.structural).toBe(false);
    expect(view.modeFilter?.currentFilter.availability.structural).toBe(false);
    expect(view.modeFilter?.activeFilterConfiguration).toBeNull();
    // The width facts stay for the readings and the panorama.
    expect(view.modeFilter?.filterWidth.availability.structural).toBe(true);
    expect(view.modeFilter?.filterWidthControlStructural).toBe(true);
    // The VFO readings stay where the frequency display shows them.
    const main = view.vfos.find((vfo) => vfo.receiver === 'MAIN' && vfo.isActiveSlot);
    expect(main?.frequencyHz).toBe(14195000);
    expect(main?.mode).toBe('USB');
    expect(main?.filter).toBe('FIL1');
  });
});

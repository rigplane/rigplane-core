/**
 * MOR-7061 — the view model on a receive-only radio (`receiveOnly`).
 *
 * No band/mode/filter choice is offered (empty lists hide the buttons and
 * their groups), while the current band, mode and filter stay readable
 * where they are shown as readings. Without the key the model is unchanged.
 * Every emitted model runs through the real `validateRadioViewModel`.
 *
 * Second round: the scope-control row (CTR/FIX, SPAN, MAIN/SUB, HOLD, REF —
 * every leaf that dispatches a radio intent) draws nothing, the MAIN/SUB
 * receiver buttons disable like an unselectable receiver while the active
 * mark stays lit, and the scan group is absent. Without the key the model
 * is unchanged.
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
  } as unknown as ServerState;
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

describe('receive-only scope, receivers and scan (MOR-7061 round 2)', () => {
  function scopeState(): ServerState {
    const state = bareState();
    return {
      ...state,
      scanning: false,
      scopeControls: {
        receiver: 0, dual: false, mode: 0, span: 3, edge: 1, hold: false,
        refDb: 0, speed: 1, duringTx: false, centerType: 0, vbwNarrow: false,
        rbw: 0, fixedEdge: null,
      },
      fieldStatus: {
        ...state.fieldStatus,
        scanning: fresh,
        'scopeControls.mode': fresh, 'scopeControls.edge': fresh,
        'scopeControls.span': fresh, 'scopeControls.speed': fresh,
        'scopeControls.hold': fresh, 'scopeControls.refDb': fresh,
        'scopeControls.dual': fresh, 'scopeControls.receiver': fresh,
        'scopeControls.duringTx': fresh, 'scopeControls.centerType': fresh,
        'scopeControls.vbwNarrow': fresh, 'scopeControls.rbw': fresh,
      },
    } as ServerState;
  }

  it('keeps the scope row, receiver buttons and scan usable without the key', () => {
    const view = model(scopeState(), caps());
    const scope = view.scopeControls!;
    // Every observed leaf is structural: CTR/FIX, SPAN, MAIN/SUB draw.
    for (const leaf of ['mode', 'edge', 'span', 'receiver', 'dual'] as const) {
      expect(scope[leaf].availability.structural).toBe(true);
    }
    // The receiver buttons select: structural and operational.
    expect(view.radioWideIndicators?.actions.main).toEqual({ structural: true, operational: true });
    expect(view.radioWideIndicators?.actions.sub).toEqual({ structural: true, operational: true });
    expect(view.disabledReasons.filter((reason) => reason.field.startsWith('receiver.'))).toEqual([]);
    // The scan group is present while the backend observes it.
    expect(view.scan?.scanning.reading).toEqual({ status: 'known', value: false });
  });

  it('draws no scope-control leaf with the key but keeps their readings', () => {
    const view = model(scopeState(), caps({ receiveOnly: true }));
    const scope = view.scopeControls!;
    for (const leaf of [
      'mode', 'edge', 'span', 'speed', 'hold', 'refDb', 'dual',
      'receiver', 'duringTx', 'centerType', 'vbwNarrow', 'rbw',
    ] as const) {
      expect(scope[leaf].availability.structural).toBe(false);
    }
    // The readings stay known for the stream mode and the native width.
    expect(scope.mode.reading).toEqual({ status: 'known', value: 0 });
    expect(scope.span.reading).toEqual({ status: 'known', value: 3 });
    expect(scope.receiver.reading).toEqual({ status: 'known', value: 0 });
  });

  it('disables the receiver buttons with the key but keeps the active mark lit', () => {
    const view = model(scopeState(), caps({ receiveOnly: true }));
    // Structural stays true (the buttons stay drawn), operational goes
    // false — the unselectable-receiver treatment, like dual watch.
    expect(view.radioWideIndicators?.actions.main).toEqual({ structural: true, operational: false });
    expect(view.radioWideIndicators?.actions.sub).toEqual({ structural: true, operational: false });
    // The same reason the page uses for a receiver that cannot be selected.
    expect(view.disabledReasons).toContainEqual({ field: 'receiver.MAIN', code: 'capability-unavailable' });
    expect(view.disabledReasons).toContainEqual({ field: 'receiver.SUB', code: 'capability-unavailable' });
    // The lit mark is a reading: the active receiver stays known.
    expect(view.activeReceiver).toEqual({ status: 'known', receiver: 'MAIN' });
  });

  it('drops the scan group with the key', () => {
    expect(model(scopeState(), caps()).scan).toBeDefined();
    expect(model(scopeState(), caps({ receiveOnly: true })).scan).toBeUndefined();
  });
});

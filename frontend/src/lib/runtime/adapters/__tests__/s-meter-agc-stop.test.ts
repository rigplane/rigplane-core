// MOR-6252: an S-meter that stands still because AGC is off, from the served
// FTX-1 capability document to the view model and the LCD display model.
import { describe, expect, it } from 'vitest';
import goldenFile from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';
import { sMeterStop } from '$lib/radio/s-meter-stop';
import { validateCapabilities, type Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import { projectPeerSplitDisplay } from '../../../../semantic/radio-display-model';
import { validateRadioViewModel } from '../../../../semantic/radio-view-model';
import { sMeterStopTitle } from '../../../../semantic/s-meter-stop-text';
import { toRadioViewModel, type MetersTxAuthority } from '../radio-view-model-adapter';

type Golden = { capabilities: Capabilities; allObserved: { data: ServerState } };
const goldens = goldenFile as unknown as Record<string, Golden>;
const caps = (model: string) => validateCapabilities(structuredClone(goldens[model].capabilities));
const receiving: MetersTxAuthority = { radioTx: 'off', txRisk: 'none' };
const transmitting: MetersTxAuthority = { radioTx: 'on', txRisk: 'confirmed-on' };
const unknownRf: MetersTxAuthority = { radioTx: 'unknown', txRisk: 'none' };

function view(model: string, agc: number, sMeter: number, tx: MetersTxAuthority = receiving) {
  const state = structuredClone(goldens[model].allObserved.data);
  state.main = { ...state.main, agc, sMeter };
  const projected = toRadioViewModel(state, caps(model), tx);
  return validateRadioViewModel(structuredClone(projected));
}

describe('sMeterStop', () => {
  it('names AGC off only on a radio that declares it, at the lowest reading', () => {
    expect(sMeterStop(caps('FTX-1'), { agc: 0, sMeter: -54 })).toBe('agc-off');
    expect(sMeterStop(caps('FTX-1'), { agc: 0, sMeter: -53 })).toBeUndefined();
    expect(sMeterStop(caps('FTX-1'), { agc: 2, sMeter: -54 })).toBeUndefined();
    expect(sMeterStop(caps('FTX-1'), { agc: 0, sMeter: null })).toBeUndefined();
    expect(sMeterStop(caps('FT-991A'), { agc: 0, sMeter: 0 })).toBe('agc-off');
    expect(sMeterStop(caps('IC-7300'), { agc: 0, sMeter: -54 })).toBeUndefined();
    expect(sMeterStop(null, { agc: 0, sMeter: -54 })).toBeUndefined();
  });
});

describe('the view model', () => {
  it('carries the reason on the receiver, the station meter and the LCD', () => {
    const stopped = view('FTX-1', 0, -54);
    const main = stopped.receiverIndicators?.find((item) => item.receiver === 'MAIN');
    const sub = stopped.receiverIndicators?.find((item) => item.receiver === 'SUB');
    expect(main?.sMeter.stoppedBy).toBe('agc-off');
    expect(sub?.sMeter.stoppedBy).toBeUndefined();
    expect(stopped.meters?.signal.stoppedBy).toBe('agc-off');
    expect(projectPeerSplitDisplay(stopped).receivers
      .find((item) => item.receiver === 'MAIN')?.sMeter.stoppedBy).toBe('agc-off');
  });

  it('says nothing while AGC is on', () => {
    expect(view('FTX-1', 0, -54).meters?.signal.stoppedBy).toBe('agc-off');
    const running = view('FTX-1', 2, -54);
    expect(running.meters?.signal.stoppedBy).toBeUndefined();
    expect(running.receiverIndicators?.some((item) => item.sMeter.stoppedBy !== undefined))
      .toBe(false);
  });

  it('says nothing on the station meter while transmitting (MOR-6475)', () => {
    expect(view('FTX-1', 0, -54).meters?.signal.stoppedBy).toBe('agc-off');
    const stopped = view('FTX-1', 0, -54, transmitting);
    expect(stopped.meters?.signal.stoppedBy).toBeUndefined();
  });

  it('says nothing when the S-meter reading is no longer live (MOR-6475)', () => {
    expect(view('FTX-1', 0, -54).meters?.signal.stoppedBy).toBe('agc-off');
    const state = structuredClone(goldens['FTX-1'].allObserved.data);
    state.main = { ...state.main, agc: 0, sMeter: -54 };
    const statuses = state.fieldStatus!;
    statuses['main.sMeter'] = { ...statuses['main.sMeter'], observed: false };
    const projected = toRadioViewModel(state, caps('FTX-1'), receiving);
    const stopped = validateRadioViewModel(structuredClone(projected));
    expect(stopped.meters?.signal.stoppedBy).toBeUndefined();
  });

  it('keeps the note on a stale-but-retained reading (MOR-6475)', () => {
    expect(view('FTX-1', 0, -54).meters?.signal.stoppedBy).toBe('agc-off');
    const state = structuredClone(goldens['FTX-1'].allObserved.data);
    state.main = { ...state.main, agc: 0, sMeter: -54 };
    const statuses = state.fieldStatus!;
    statuses['main.sMeter'] = { ...statuses['main.sMeter'], freshness: 'stale' };
    const projected = toRadioViewModel(state, caps('FTX-1'), receiving);
    const stopped = validateRadioViewModel(structuredClone(projected));
    expect(stopped.meters?.signal.stoppedBy).toBe('agc-off');
    const unknownState = structuredClone(goldens['FTX-1'].allObserved.data);
    unknownState.main = { ...unknownState.main, agc: 0, sMeter: -54 };
    const unknownStatuses = unknownState.fieldStatus!;
    unknownStatuses['main.sMeter'] = { ...unknownStatuses['main.sMeter'], freshness: 'stale' };
    const unknownProjected = toRadioViewModel(unknownState, caps('FTX-1'), unknownRf);
    const unknownStopped = validateRadioViewModel(structuredClone(unknownProjected));
    expect(unknownStopped.meters?.signal.stoppedBy).toBeUndefined();
  });

  it('refuses an unknown reason', () => {
    const broken = structuredClone(view('FTX-1', 0, -54)) as unknown as {
      meters: { signal: { stoppedBy: string } };
    };
    broken.meters.signal.stoppedBy = 'squelch';
    expect(() => validateRadioViewModel(broken)).toThrow(/stoppedBy/);
  });
});

it('has a tooltip text for the reason and none without one', () => {
  expect(sMeterStopTitle('agc-off')).toContain('AGC off');
  expect(sMeterStopTitle(undefined)).toBeUndefined();
});

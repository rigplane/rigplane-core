import { describe, expect, it, vi } from 'vitest';
import {
  createScopeView, confirmedFollowLegView, panView, zoomView, viewCenterHz, viewSpanHz, scopeSubscription,
  negotiateScopeFeatures, scopeSubscribeMessage, scopeRequestedMaxFps, scopeSpanLimits, LEGACY_SCOPE_MAX_FPS,
} from '../scope-view';

describe('scope view', () => {
  it('prioritizes gesture, burst, pending and confirmed and emits only effective moves', () => {
    const model = createScopeView({ startHz: 100, endHz: 200 });
    const listener = vi.fn();
    const unsubscribe = model.subscribe(listener);
    model.set('pending', { startHz: 110, endHz: 210 });
    model.set('tuningBurst', { startHz: 120, endHz: 220 });
    model.set('gesture', { startHz: 130, endHz: 230 });
    model.set('pending', { startHz: 111, endHz: 211 });
    model.set('gesture', { startHz: 130, endHz: 230 });
    expect(listener).toHaveBeenCalledTimes(4); // initial value plus three effective moves
    model.set('gesture', null);
    model.set('tuningBurst', null);
    model.set('pending', null);
    expect(listener.mock.calls.slice(-3).map(([v]) => v.startHz)).toEqual([120, 111, 100]);
    unsubscribe();
  });
  it('emits once per pointer move without frames', () => {
    const model = createScopeView({ startHz: 100, endHz: 200 });
    const listener = vi.fn();
    model.subscribe(listener);
    for (let i = 1; i <= 25; i++) model.set('gesture', { startHz: 100 + i, endHz: 200 + i });
    expect(listener).toHaveBeenCalledTimes(26);
  });
  it('derives center and span and pans and zooms independently of a source', () => {
    const view = { startHz: 100, endHz: 200 };
    expect(viewCenterHz(view)).toBe(150);
    expect(viewSpanHz(view)).toBe(100);
    expect(panView(view, 20)).toEqual({ startHz: 120, endHz: 220 });
    expect(zoomView(view, 0.5)).toEqual({ startHz: 125, endHz: 175 });
  });
  it('centres the follow confirmed leg on the radio confirmed frequency, not a stale tuple (MOR-4451)', () => {
    // Held-key shape: the passband tuple still holds the last proven
    // frequency while the spectrum authority already observes the VFO
    // ahead. The confirmed leg — the base the pending leg falls back to
    // when the set_freq ack clears — must sit on the confirmed frequency.
    const tupleHz = 14_050_000;
    const confirmedHz = 14_051_000;
    const spanHz = 100_000;
    const geometryView = { startHz: 14_000_000, endHz: 14_100_000 };
    const leg = confirmedFollowLegView({
      fixed: false,
      authorityFrequencyHz: confirmedHz,
      displayFrequencyHz: tupleHz,
      spanHz,
      geometryView,
      crop: null,
    });
    expect(viewCenterHz(leg)).toBe(confirmedHz);
    const model = createScopeView(leg);
    const centres: number[] = [];
    model.subscribe((view) => centres.push(viewCenterHz(view)));
    model.set('pending', panView(leg, 500));
    model.set('pending', null);
    expect(centres).toEqual([confirmedHz, confirmedHz + 500, confirmedHz]);
    for (const centre of centres) expect(centre).toBeGreaterThanOrEqual(confirmedHz);
  });
  it('falls back to the tuple frequency only while the authority is unobserved (MOR-4451)', () => {
    const tupleHz = 14_050_000;
    const leg = confirmedFollowLegView({
      fixed: false,
      authorityFrequencyHz: null,
      displayFrequencyHz: tupleHz,
      spanHz: 100_000,
      geometryView: { startHz: 14_000_000, endHz: 14_100_000 },
      crop: null,
    });
    expect(viewCenterHz(leg)).toBe(tupleHz);
  });
  it('computes subscription inputs and pauses hidden or zero width surfaces', () => {
    const view = { startHz: 100, endHz: 200 };
    const input = { sourceId: 'radio', receiver: 0, view, width: 1024, visible: true, maxFps: 15 };
    expect(scopeSubscription(input)).toEqual({ sourceId: 'radio', receiver: 0, view, width: 1024, maxFps: 15 });
    expect(scopeSubscription({ ...input, visible: false }).maxFps).toBe(0);
    expect(scopeSubscription({ ...input, width: 0 }).maxFps).toBe(0);
    expect(scopeSubscription({ ...input, sourceId: 'iq', receiver: null, width: 700, maxFps: 10 })).toEqual({ sourceId: 'iq', receiver: null, view, width: 700, maxFps: 10 });
  });
  it('asks on subscribe only for the features the server advertised and this client uses (MOR-5509 S1)', () => {
    const view = { startHz: 100, endHz: 200 };
    for (const advertised of [undefined, null, [], ['device-id', 'pace'], ['ext-future']]) expect(negotiateScopeFeatures(advertised)).toEqual([]);
    expect(negotiateScopeFeatures(['ext'])).toEqual(['ext']);
    expect(negotiateScopeFeatures(['device-id', 'pace', 'ext'])).toEqual(['ext']);
    const subscription = scopeSubscription({ sourceId: 'iq_fft', receiver: null, view, width: 700, visible: true, maxFps: 20 });
    expect(scopeSubscribeMessage(subscription, [])).toEqual({ type: 'subscribe', ...subscription });
    expect(scopeSubscribeMessage(subscription, ['ext'])).toEqual({ type: 'subscribe', ...subscription, features: ['ext'] });
    expect(scopeSubscribeMessage({ ...subscription, requestSeq: 4 }, ['ext']))
      .toEqual({ type: 'subscribe', ...subscription, requestSeq: 4, features: ['ext'] });
  });
  it('asks for the source-specific ceiling, and the legacy rate where none is published (MOR-5509 S1, Revision 5)', () => {
    const caps = { scopeSourceCaps: {
      radio: { spanChoicesHz: [], minSpanHz: null, maxSpanHz: null, maxFps: 30 },
      iq_fft: { spanChoicesHz: [], minSpanHz: 1000, maxSpanHz: 2000000, maxFps: 10 },
      audio_fft: { spanChoicesHz: [], minSpanHz: null, maxSpanHz: null, maxFps: 30 },
    } };
    // The radio's 30 is a ceiling, not a target: track 1 keeps the radio panorama at 20.
    expect(scopeRequestedMaxFps(caps, 'radio')).toBe(20);
    // A source that delivers less than 20 is asked for what it delivers.
    expect(scopeRequestedMaxFps(caps, 'iq_fft')).toBe(10);
    expect(scopeRequestedMaxFps(caps, 'audio_fft')).toBe(30);
    expect(scopeRequestedMaxFps(null, 'audio_fft')).toBe(LEGACY_SCOPE_MAX_FPS);
    expect(scopeRequestedMaxFps({ scopeSourceCaps: {} }, 'audio_fft')).toBe(20);
    expect(scopeRequestedMaxFps({ scopeSourceCaps: { audio_fft: { ...caps.scopeSourceCaps.audio_fft, maxFps: 45 } } }, 'audio_fft')).toBe(30);
    expect(scopeRequestedMaxFps(null, 'radio')).toBe(20);
  });
  it('takes the zoom floor and ceiling from the source caps, else from its presets (MOR-5509 S1)', () => {
    const radio = { spanChoicesHz: [5000, 10000, 100000], minSpanHz: null, maxSpanHz: null, maxFps: 30 };
    expect(scopeSpanLimits(radio, { choicesHz: radio.spanChoicesHz, binFloorHz: 40 })).toEqual({ floorHz: 40, ceilingHz: 100000 });
    const iq = { spanChoicesHz: [], minSpanHz: 1000, maxSpanHz: 2000000, maxFps: 20 };
    expect(scopeSpanLimits(iq, { choicesHz: [], binFloorHz: 0 })).toEqual({ floorHz: 1000, ceilingHz: 2000000 });
    // A stated limit wins over the presets; an unstated one falls back to them.
    expect(scopeSpanLimits({ ...iq, spanChoicesHz: [3000], minSpanHz: null, maxSpanHz: null }, { choicesHz: [3000], binFloorHz: 25 }))
      .toEqual({ floorHz: 25, ceilingHz: 3000 });
    // The SDR's zoom ends are its own caps with or without presets (design 3.7).
    expect(scopeSpanLimits(iq, { choicesHz: undefined, binFloorHz: 0 })).toEqual({ floorHz: 1000, ceilingHz: 2000000 });
    // A null ceiling states no limit: it defers to the presets, and a source
    // without any (an IQ source) zooms out until the server clips the grant.
    expect(scopeSpanLimits({ ...iq, maxSpanHz: null }, { choicesHz: [], binFloorHz: 0 })).toEqual({ floorHz: 1000, ceilingHz: null });
    // No caps and no presets: nothing is stated, the source zooms freely.
    expect(scopeSpanLimits(null, { choicesHz: undefined, binFloorHz: 0 })).toEqual({ floorHz: null, ceilingHz: null });
  });
});

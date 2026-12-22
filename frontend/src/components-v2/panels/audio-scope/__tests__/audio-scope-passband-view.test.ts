/**
 * MOR-4604 / MOR-5865 — audio_fft surfaces subscribe to one follow view: the
 * Audio Scope window, built from observed facts only (the server crops the FFT
 * to the same window), or the whole audio range when a fact is missing. The hub
 * grants at most the source's native bins across the whole view (no upsampling),
 * so only a window-sized view delivers native resolution.
 */
import { describe, expect, it } from 'vitest';
import { getPassbandEdgesHz } from '$lib/radio/passband';
import { measuredPbtRawToHz } from '$lib/radio/filter-controls';
import { parseCurrentScopeFrame } from '$lib/runtime/scope-frame';
import {
  audioScopeCarrier,
  audioScopeDisplayWindow,
  audioScopePassband,
  audioScopePassbandView,
  audioScopeProjection,
  audioScopeToneMarkers,
  audioScopeWindow,
} from '$lib/runtime/adapters/scope-adapter';
import { toAudioSpectrumProps } from '$lib/runtime/props/panel-props';
import type { Capabilities } from '$lib/types/capabilities';
import {
  FTX1_STATE,
  FTX1_CAPABILITIES,
} from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';
import {
  IC7300_AUDIO_CAPS as IC7300_CAPABILITIES, IC7300_AUDIO_STATE as IC7300_STATE,
  AXIS_H, AXIS_W, audioState, geometryOver, grantedFrame, hasOutline, passbandEdge, renderOnce, tracePeakX,
} from './audio-scope-fixture';

/** The IC-7300 and IC-7610 `[rtty]` row: mark 2125, shift 170, the dial on mark. */
const IC7300_RTTY_CAPS: Capabilities = {
  ...IC7300_CAPABILITIES, rttyTones: { markHz: 2125, shiftHz: 170, dial: 'mark' },
};
/** The follow span is the window's audio width: Nyquist on one side of the dial, twice it across both. */
const SIDEBAND_RANGE = { follow: 'vfo', spanHz: 24000 };
const BOTH_SIDES_RANGE = { follow: 'vfo', spanHz: 48000 };

describe('audioScopePassbandView (MOR-4604, MOR-5865)', () => {
  it('requests a follow view as wide as the observed passband plus margin', () => {
    // CW 500 Hz at a 600 Hz pitch: drawn 350..850 Hz, margin 500/8 = 62.5 on both sides.
    expect(audioScopePassbandView(audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500, cwPitch: 600 }), IC7300_CAPABILITIES))
      .toEqual({ follow: 'vfo', spanHz: 625 });
  });

  it('SSB requests the whole audio range with a reported width (R2)', () => {
    for (const mode of ['USB', 'LSB']) {
      expect(audioScopePassbandView(audioState(IC7300_STATE, { mode, filterWidth: 2400 }), IC7300_CAPABILITIES), mode)
        .toEqual(SIDEBAND_RANGE);
    }
  });

  it('does not change while tuning, across sides or the CW pitch carrier', () => {
    const base = audioScopePassbandView(audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500, cwPitch: 600 }), IC7300_CAPABILITIES);
    for (const patch of [
      { freqHz: 14_188_500 },
      { freqHz: 7_074_000 },
      { mode: 'CW-R' },
      { cwPitch: 700 },
    ]) {
      expect(audioScopePassbandView(audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500, cwPitch: 600, ...patch }), IC7300_CAPABILITIES))
        .toEqual(base);
    }
  });

  it.each(['AM', 'FM', 'WFM'] as const)('%s: an IF filter width is never the audio range — the whole range (R5)', (mode) => {
    for (const filterWidth of [6000, 12000, 150000]) {
      expect(audioScopePassbandView(audioState(FTX1_STATE, { mode, filterWidth }), FTX1_CAPABILITIES), `${mode} ${filterWidth}`)
        .toEqual(BOTH_SIDES_RANGE);
    }
  });

  it('requests the same whole audio range while the filter width is unobserved', () => {
    // The IC-7300 capture never observed main.filterWidth; SSB does not need it.
    expect(audioScopePassbandView(IC7300_STATE, IC7300_CAPABILITIES)).toEqual(SIDEBAND_RANGE);
  });

  it('maps the granted window through the observed carrier (USB and LSB)', () => {
    for (const [mode, lower] of [['USB', false], ['LSB', true]] as const) {
      const state = audioState(IC7300_STATE, { mode, filterWidth: 2400 });
      const carrier = audioScopeCarrier(state, IC7300_CAPABILITIES);
      expect(carrier).toEqual({ carrierHz: 14188000, lower });
      // The source centres the 24 kHz follow view on the whole audio range of
      // the sideband: the view IS the audio, nothing outside it is granted.
      const view = lower ? { startHz: 14_164_000, endHz: 14_188_000 } : { startHz: 14_188_000, endHz: 14_212_000 };
      const projection = audioScopeProjection(geometryOver(view), state, IC7300_CAPABILITIES)!;
      const span = view.endHz - view.startHz;
      expect(view.startHz + projection.zero * span).toBeCloseTo(14188000, 6);
      expect(projection.perHz).toBeCloseTo((lower ? -1 : 1) / span, 12);
      expect(projection.spanHz).toBeCloseTo(lower ? 14188000 - view.startHz : view.endHz - 14188000, 6);
    }
  });
});

/** The shared passband expressed in audio Hz. */
describe('audioScopePassband (MOR-5865)', () => {
  const STATIONS = [
    // `reverseLower`: whether the reverse CW name mirrors the axis. `CW-R`
    // says only "the other side than normal" and the normal side is not
    // observed (R3), so nothing is mirrored; `CW-L` names its side.
    ['IC-7300', IC7300_STATE, IC7300_CAPABILITIES, 'CW', 'CW-R', false],
    ['FTX-1', FTX1_STATE, FTX1_CAPABILITIES, 'CW-U', 'CW-L', true],
  ] as const;

  it.each(STATIONS)('%s: CW is the pitch ± half the width; only a name that says the side mirrors (%s)', (_name, base, caps, cw, cwReverse, reverseLower) => {
    for (const [mode, lower] of [[cw, false], [cwReverse, reverseLower]] as const) {
      const state = audioState(base, { mode, filterWidth: 500, cwPitch: 600 });
      // The audio edges are the same on both sides: audio pitch is audio pitch.
      expect(audioScopePassband(state, caps), `${mode} passband`).toEqual({ lowHz: 350, highHz: 850, position: 'observed' });
      expect(audioScopeCarrier(state, caps)?.lower, `${mode} sideband`).toBe(lower);
      const window = audioScopeWindow(state, caps)!;
      expect([window.fromHz, window.toHz], `${mode} window`).toEqual([287.5, 912.5]);
      expect(window).toMatchObject({ spanHz: 625, carrierOffsetHz: lower ? 600 : -600, cropped: true });
    }
  });

  it.each([
    ['USB', 2400, [0, 24000], false, 24000, [300, 2700]],
    ['DATA-U', 1200, [0, 24000], false, 24000, [900, 2100]],
    ['LSB', 2400, [24000, 0], true, 24000, [300, 2700]],
    ['DATA-L', 1200, [24000, 0], true, 24000, [900, 2100]],
    ['DSB', 6000, [0, 24000], false, 24000, null],
    ['AM', 6000, [-24000, 24000], false, 48000, [-3000, 3000]],
    ['FM', 12000, [-24000, 24000], false, 48000, [-6000, 6000]],
  ] as const)('%s keeps the whole audio range independently of its outline', (mode, filterWidth, [fromHz, toHz], lower, spanHz, edges) => {
    const caps = mode.startsWith('DATA-') ? FTX1_CAPABILITIES : IC7300_CAPABILITIES;
    const state = audioState(mode.startsWith('DATA-') ? FTX1_STATE : IC7300_STATE, { mode, filterWidth });
    const outline = edges && { lowHz: edges[0], highHz: edges[1], position: 'convention' };
    expect(audioScopePassband(state, caps)).toEqual(outline);
    if (outline && fromHz >= 0) {
      expect(getPassbandEdgesHz(mode, filterWidth, { kind: 'none' })).toMatchObject(lower
        ? { lowHz: 0 - outline.highHz, highHz: 0 - outline.lowHz }
        : { lowHz: outline.lowHz, highHz: outline.highHz });
    }
    const top = Math.max(4000, filterWidth * 1.5);
    expect(audioScopeDisplayWindow(state, caps)).toEqual(
      fromHz < 0 ? null : lower ? { fromHz: top, toHz: 0 } : { fromHz: 0, toHz: top },
    );
    expect(audioScopeWindow(state, caps)).toEqual({ fromHz, toHz, spanHz, outline, carrierOffsetHz: 0, lower, cropped: false });
    // The span is the audio width itself, so no granted column falls outside the audio.
    expect(audioScopePassbandView(state, caps)).toEqual({ follow: 'vfo', spanHz: spanHz });
    expect(audioScopeCarrier(state, caps)).toEqual({ carrierHz: state.main.freqHz, lower });
  });

  it.each(['USB', 'LSB'] as const)('%s draws the RF overlap at the corresponding audio offsets', (mode) => {
    const width = 2400;
    const state = audioState(IC7300_STATE, { mode, filterWidth: width, pbtInner: 200, pbtOuter: 56 });
    const rf = getPassbandEdgesHz(mode, width, { kind: 'twin-pbt',
      innerHz: measuredPbtRawToHz(200, width, 50)!, outerHz: measuredPbtRawToHz(56, width, 50)! })!;
    expect(audioScopePassband(state, IC7300_CAPABILITIES)).toEqual({
      lowHz: mode === 'LSB' ? -rf.highHz : rf.lowHz,
      highHz: mode === 'LSB' ? -rf.lowHz : rf.highHz,
      position: 'convention',
    });
    expect(audioScopePassband(state, IC7300_CAPABILITIES)).toMatchObject({ lowHz: 1000, highHz: 2000 });
    expect(audioScopePassbandView(state, IC7300_CAPABILITIES)).toEqual(SIDEBAND_RANGE);
    expect(audioScopePassband(audioState(state, { pbtOuter: null }), IC7300_CAPABILITIES)).toBeNull();
  });

  it('keeps all four CW wire window values with a native shift', () => {
    const state = audioState(FTX1_STATE, { mode: 'CW-L', filterWidth: 500, cwPitch: 600, ifShift: 200 });
    expect(audioScopeWindow(state, FTX1_CAPABILITIES)).toMatchObject({
      fromHz: 487.5, toHz: 1112.5, spanHz: 625, carrierOffsetHz: 800, lower: true,
      outline: { lowHz: 550, highHz: 1050, position: 'observed' },
    });
    expect(audioScopePassband(audioState(state, { ifShift: null }), FTX1_CAPABILITIES)).toBeNull();
  });

  it('clips a filter wider than twice the pitch at the carrier, where the audio starts', () => {
    // IC-7300 CW: a 3600 Hz filter at a 600 Hz pitch passes audio 0..2400 Hz.
    expect(audioScopePassband(audioState(IC7300_STATE, { mode: 'CW', filterWidth: 3600, cwPitch: 600 }), IC7300_CAPABILITIES))
      .toEqual({ lowHz: 0, highHz: 2400, position: 'observed' });
  });

  it('CW pitch unread: the whole range, no outline, the carrier on the dial', () => {
    // The IC-7300 capture never observed cwPitch: nothing is guessed (R1, R3).
    const state = audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500 });
    expect(audioScopeCarrier(state, IC7300_CAPABILITIES)).toEqual({ carrierHz: 14188000, lower: false });
    expect(audioScopePassband(state, IC7300_CAPABILITIES)).toBeNull();
    expect(audioScopePassbandView(state, IC7300_CAPABILITIES)).toEqual(SIDEBAND_RANGE);
  });

  it('is unknown while the filter width or the carrier is unread', () => {
    expect(audioScopePassband(audioState(IC7300_STATE, { mode: 'CW', cwPitch: 600 }), IC7300_CAPABILITIES)).toBeNull();
    const unreadPitch = audioState(FTX1_STATE, { mode: 'CW-U', filterWidth: 500, cwPitch: null });
    expect(audioScopePassband(unreadPitch, FTX1_CAPABILITIES)).toBeNull();
    // A sided CW name without its pitch has no window at all: the server refuses the frame too.
    expect(audioScopeWindow(unreadPitch, FTX1_CAPABILITIES)).toBeNull();
    expect(audioScopePassband(null, IC7300_CAPABILITIES)).toBeNull();
    expect(audioScopeWindow(null, IC7300_CAPABILITIES)).toBeNull();
  });

  it.each(STATIONS)('%s: the granted window is the CW passband plus a 1/8 margin per side', (_name, base, caps, cw) => {
    const state = audioState(base, { mode: cw, filterWidth: 500, cwPitch: 600 });
    const passband = audioScopePassband(state, caps)!;
    const { projection } = grantedFrame(state, caps, 0, null);
    const edges = [passband.lowHz, passband.highHz]
      .map((hz) => projection.zero + hz * projection.perHz).sort((a, b) => a - b);
    expect(edges[0]).toBeCloseTo(0.1, 9);
    expect(edges[1]).toBeCloseTo(0.9, 9);
  });

  it.each([250, 500])('IC-7300 RTTY with a %i Hz filter: the documented pair is a default, never a zoom (R4)', (filterWidth) => {
    const state = audioState(IC7300_STATE, { mode: 'RTTY', filterWidth });
    // The profile's tones are the manual's defaults: an operator may run
    // another mark tone (1275 Hz), so the window is the whole audio range and
    // the request never narrows around the pair.
    const window = audioScopeWindow(state, IC7300_RTTY_CAPS)!;
    expect(window).toMatchObject({ fromHz: 0, toHz: 24000, spanHz: 24000, cropped: false, lower: false,
      outline: { lowHz: 2125 - filterWidth / 2, highHz: 2125 + filterWidth / 2, position: 'convention' } });
    expect(audioScopePassbandView(state, IC7300_RTTY_CAPS)).toEqual(SIDEBAND_RANGE);
    // The pair only places the frame: the dial shows the mark tone.
    expect(audioScopeCarrier(state, IC7300_RTTY_CAPS)).toEqual({ carrierHz: 14188000 - 2125, lower: false });
    // ...and draws its markers, each labelled as the default it is.
    expect(audioScopeToneMarkers(state, IC7300_RTTY_CAPS)).toEqual([
      { id: 'rtty-mark', hz: 2125, label: 'M 2125 (default)' },
      { id: 'rtty-space', hz: 2295, label: 'S 2295 (default)' },
    ]);
  });

  it('uses the documented centre-dial RTTY tone and leaves the frame unchanged', () => {
    const caps: Capabilities = { ...IC7300_RTTY_CAPS, rttyTones: { markHz: 2125, shiftHz: 170, dial: 'centre' } };
    const state = audioState(IC7300_STATE, { mode: 'RTTY', filterWidth: 500 });
    expect(audioScopeWindow(state, caps)).toMatchObject({
      fromHz: 0, toHz: 24000, spanHz: 24000, carrierOffsetHz: -2210, cropped: false,
      outline: { lowHz: 1960, highHz: 2460, position: 'convention' },
    });
  });

  it.each(STATIONS)('%s: handed to the renderer, a tone on the pitch lands at the centre of the drawn outline', (_name, base, caps, cw) => {
    const state = audioState(base, { mode: cw, filterWidth: 500, cwPitch: 600 });
    const { spanHz, projection, pixels } = grantedFrame(state, caps, 0, 600);
    const { strokes } = renderOnce(AXIS_W, AXIS_H, {
      pixels, bandwidth: spanHz, projection, passband: audioScopePassband(state, caps), ...toAudioSpectrumProps(state, caps),
    });
    const edge = passbandEdge(strokes);
    expect(edge.bl).toBeCloseTo(AXIS_W * 0.1, 1);
    expect(edge.br).toBeCloseTo(AXIS_W * 0.9, 1);
    expect(Math.abs(tracePeakX(strokes) - AXIS_W / 2)).toBeLessThanOrEqual(2);
  });
});

describe('audioScopeWindow fallbacks and the outline gate (MOR-5865)', () => {
  it.each(['USB', 'LSB', 'RTTY', 'DSB'])('keeps the full trace and draws an outline only when the source supplies %s edges', (mode) => {
    const state = audioState(IC7300_STATE, { mode, filterWidth: 2400 });
    const lower = mode === 'LSB';
    const { spanHz, projection, pixels } = grantedFrame(state, IC7300_CAPABILITIES, lower ? -12000 : 12000, 12000);
    const { strokes } = renderOnce(AXIS_W, AXIS_H, {
      ...toAudioSpectrumProps(state, IC7300_CAPABILITIES), pixels, bandwidth: spanHz, projection, passband: audioScopePassband(state, IC7300_CAPABILITIES),
    });
    expect(hasOutline(strokes)).toBe(mode === 'USB' || mode === 'LSB');
    expect(tracePeakX(strokes)).toBeCloseTo(AXIS_W / 2, -1);
  });

  it('does not crop the unqualified trace to the assumed filter width', () => {
    const state = audioState(IC7300_STATE, { mode: 'USB', filterWidth: 2400 });
    const pixels = new Uint8Array(400);
    pixels[320] = 160;
    const { strokes } = renderOnce(AXIS_W, AXIS_H, {
      ...toAudioSpectrumProps(state, IC7300_CAPABILITIES), pixels, bandwidth: 48000, passband: null,
    });
    expect(hasOutline(strokes)).toBe(false);
    expect(tracePeakX(strokes)).toBeGreaterThan(AXIS_W * 0.7);
  });

  it('CW-L with an unread filter width keeps its side and its pitch over the whole audio range (MOR-5865)', () => {
    const state = audioState(IC7300_STATE, { mode: 'CW-L', filterWidth: null, cwPitch: 600 });
    // The server's own fallback: a lower-sideband frame of the whole range, the carrier on the dial.
    expect(audioScopeWindow(state, IC7300_CAPABILITIES)).toEqual({
      fromHz: 24000, toHz: 0, spanHz: 24000, outline: null, carrierOffsetHz: 0, lower: true, cropped: false,
    });
    expect(audioScopePassbandView(state, IC7300_CAPABILITIES)).toEqual(SIDEBAND_RANGE);
    const dial = state.main!.freqHz!;
    // A projection, not null: the axis runs right to left from the dial.
    expect(audioScopeProjection(geometryOver({ startHz: dial - 24000, endHz: dial }), state, IC7300_CAPABILITIES))
      .toEqual({ zero: 1, perHz: -1 / 24000, spanHz: 24000 });
    // The observed pitch is still marked where the station sits.
    expect(audioScopeToneMarkers(state, IC7300_CAPABILITIES)).toEqual([{ id: 'cw', hz: 600, label: 'CW 600' }]);
  });

  it('draws MAIN’s known outline while the active receiver reports no width (MOR-5865 R6)', () => {
    // MAIN CW: 600 Hz pitch, 500 Hz filter, so the passband is audio 350..850 Hz.
    const state = audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500, cwPitch: 600 });
    const { spanHz, projection, pixels } = grantedFrame(state, IC7300_CAPABILITIES, 0, 600);
    // SUB is selected and reports no width: the panel's `filterWidth` prop is
    // the NaN `toAudioSpectrumProps` yields for an unread width. The outline is
    // the framed receiver's own fact, not the active receiver's control state.
    const props = toAudioSpectrumProps(state, IC7300_CAPABILITIES);
    const { strokes } = renderOnce(AXIS_W, AXIS_H, {
      pixels, bandwidth: spanHz, projection, passband: audioScopePassband(state, IC7300_CAPABILITIES),
      ...props, filterWidth: Number.NaN,
    });
    const edge = passbandEdge(strokes);
    expect(edge.bl).toBeCloseTo(AXIS_W * 0.1, 1);
    expect(edge.br).toBeCloseTo(AXIS_W * 0.9, 1);
  });
});

/** One audio_fft wire frame whose extension area carries only the axis TLV (0x02). */
function axisFrame(view: { startHz: number; endHz: number }, carrierHz: number, lower: boolean, width = 8): ArrayBuffer {
  const identity = 'audio-scope';
  const bytes = new Uint8Array(56 + identity.length + 2 + 11 + width);
  const wire = new DataView(bytes.buffer);
  wire.setUint8(0, 2); // message type
  wire.setUint8(1, 1); // source: audio_fft
  wire.setUint8(2, 2 | 8); // pixels + extension area
  wire.setUint8(3, identity.length);
  wire.setUint16(6, width, true);
  wire.setUint32(8, 1, true); // epoch
  wire.setBigInt64(16, -1n, true);
  wire.setFloat64(24, view.startHz, true); wire.setFloat64(32, view.endHz, true);
  wire.setFloat64(40, view.startHz, true); wire.setFloat64(48, view.endHz, true);
  bytes.set(new TextEncoder().encode(identity), 56);
  let offset = 56 + identity.length;
  wire.setUint16(offset, 11, true); offset += 2;
  wire.setUint8(offset, 0x02); wire.setUint8(offset + 1, 9); offset += 2;
  wire.setUint8(offset, lower ? 1 : 0); wire.setFloat64(offset + 1, carrierHz, true);
  return bytes.buffer;
}

describe('the audio axis rides the frame (MOR-5865)', () => {
  it('a pre-retune frame delivered after a +100 Hz control update keeps 600 Hz', () => {
    const dial = 14_100_000;
    // CW, 500 Hz filter, 600 Hz pitch: the server's view is dial ±312.5 and
    // audio 0 Hz sits 600 Hz below the dial.
    const view = { startHz: dial - 312.5, endHz: dial + 312.5 };
    const parsed = parseCurrentScopeFrame(axisFrame(view, dial - 600, false), { source: 'audio_fft', sourceId: 'audio-scope', epoch: 1 });
    if (!parsed.ok) throw new Error(parsed.reason);
    expect(parsed.frame.audioAxis).toEqual({ carrierHz: dial - 600, lower: false });
    // The +100 Hz control update lands before this frame is delivered.
    const after = audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500, cwPitch: 600, freqHz: dial + 100 });
    const geometry = geometryOver(view);
    const projection = audioScopeProjection(geometry, after, IC7300_CAPABILITIES, parsed.frame)!;
    // The middle of the view is the station: 600 Hz above the carrier the
    // frame was produced with, whatever the control state says now.
    expect((0.5 - projection.zero) / projection.perHz).toBeCloseTo(600, 6);
    // A frame that states no axis still reads the control state at arrival.
    const stateOnly = audioScopeProjection(geometry, after, IC7300_CAPABILITIES)!;
    expect((0.5 - stateOnly.zero) / stateOnly.perHz).toBeCloseTo(500, 6);
  });

  it('a lower-side frame keeps its descending axis', () => {
    const dial = 14_100_000;
    const view = { startHz: dial - 24000, endHz: dial };
    const parsed = parseCurrentScopeFrame(axisFrame(view, dial, true), { source: 'audio_fft', sourceId: 'audio-scope', epoch: 1 });
    if (!parsed.ok) throw new Error(parsed.reason);
    const projection = audioScopeProjection(geometryOver(view), null, null, parsed.frame)!;
    expect(projection.zero).toBeCloseTo(1, 12);
    expect(projection.perHz).toBeCloseTo(-1 / 24000, 18);
    expect(projection.spanHz).toBeCloseTo(24000, 6);
  });
});

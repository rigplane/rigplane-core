/**
 * MOR-4604 — audio_fft surfaces subscribe to a follow view as wide as the
 * drawn passband plus a small margin (the source anchors it on the passband)
 * instead of a fixed 48 kHz follow view. The hub grants at most the source's native bins across the
 * whole view (no upsampling), so only a passband-sized view delivers native
 * resolution to the trapezoid.
 */
import { describe, expect, it } from 'vitest';
import {
  audioScopeCarrier,
  audioScopePassband,
  audioScopePassbandView,
  audioScopeProjection,
} from '$lib/runtime/adapters/scope-adapter';
import { toAudioSpectrumProps } from '$lib/runtime/props/panel-props';
import type { Capabilities } from '$lib/types/capabilities';
import {
  IC7300_STATE,
  IC7300_CAPABILITIES,
} from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import {
  FTX1_STATE,
  FTX1_CAPABILITIES,
} from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';
import {
  AXIS_H, AXIS_W, audioState, geometryOver, grantedFrame, passbandEdge, renderOnce, tracePeakX,
} from './audio-scope-fixture';

describe('audioScopePassbandView (MOR-4604)', () => {
  it('requests a follow view as wide as the drawn passband plus margin', () => {
    const state = audioState(IC7300_STATE, { filterWidth: 2400 });
    // 2400 Hz drawn, margin 2400/8 = 300 on both sides.
    expect(audioScopePassbandView(state, IC7300_CAPABILITIES)).toEqual({ follow: 'vfo', spanHz: 3000 });
  });

  it('does not change while tuning, across sidebands or the CW pitch carrier', () => {
    const base = audioScopePassbandView(audioState(IC7300_STATE, { filterWidth: 2400 }), IC7300_CAPABILITIES);
    for (const patch of [
      { freqHz: 14_188_500, filterWidth: 2400 },
      { freqHz: 7_074_000, filterWidth: 2400 },
      { mode: 'LSB', filterWidth: 2400 },
      { mode: 'CW-U', filterWidth: 2400, cwPitch: 700 },
    ]) {
      expect(audioScopePassbandView(audioState(IC7300_STATE, patch), IC7300_CAPABILITIES)).toEqual(base);
    }
  });

  it('follows the filter width: AM 6 kHz on the FTX-1', () => {
    const state = audioState(FTX1_STATE, { mode: 'AM', filterWidth: 6000 });
    expect(audioScopePassbandView(state, FTX1_CAPABILITIES)).toEqual({ follow: 'vfo', spanHz: 7500 });
  });

  it('clamps the drawn range at the audio Nyquist for broadcast-wide filters', () => {
    const state = audioState(FTX1_STATE, { mode: 'WFM', filterWidth: 150000 });
    // drawn = min(150000, 48000/2) = 24000, margin 3000 each side.
    expect(audioScopePassbandView(state, FTX1_CAPABILITIES)).toEqual({ follow: 'vfo', spanHz: 30000 });
  });

  it('keeps the 48 kHz follow view while the filter width is unobserved', () => {
    // The IC-7300 capture never observed main.filterWidth.
    expect(audioScopePassbandView(IC7300_STATE, IC7300_CAPABILITIES))
      .toEqual({ follow: 'vfo', spanHz: 48000 });
  });

  it('maps the granted passband window through the observed carrier (USB and LSB)', () => {
    for (const [mode, lower] of [['USB', false], ['LSB', true]] as const) {
      const state = audioState(IC7300_STATE, { mode, filterWidth: 2400 });
      const carrier = audioScopeCarrier(state, IC7300_CAPABILITIES);
      expect(carrier).toEqual({ carrierHz: 14188000, lower });
      // The source anchors the 3000 Hz follow window on the passband midpoint.
      const view = lower ? { startHz: 14_185_300, endHz: 14_188_300 } : { startHz: 14_187_700, endHz: 14_190_700 };
      const projection = audioScopeProjection(geometryOver(view), state, IC7300_CAPABILITIES)!;
      const span = view.endHz - view.startHz;
      expect(view.startHz + projection.zero * span).toBeCloseTo(14188000, 6);
      expect(projection.perHz).toBeCloseTo((lower ? -1 : 1) / span, 12);
      expect(projection.spanHz).toBeCloseTo(lower ? 14188000 - view.startHz : view.endHz - 14188000, 6);
    }
  });
});

/** The server's own passband mapping (`rigplane/web/scope_sources.py`), as
 *  the audio frequencies the receiver passes: 0 Hz is the carrier that
 *  `audioScopeCarrier` reports, so a mirrored sideband reads the same band. */
describe('audioScopePassband (MOR-5865)', () => {
  const STATIONS = [
    ['IC-7300', IC7300_STATE, IC7300_CAPABILITIES, 'CW', 'CW-R'],
    ['FTX-1', FTX1_STATE, FTX1_CAPABILITIES, 'CW-U', 'CW-L'],
  ] as const;

  it.each(STATIONS)('%s: CW is the pitch ± half the width, mirrored on the reverse side', (_name, base, _caps, cw, cwReverse) => {
    for (const [mode, lower] of [[cw, false], [cwReverse, true]] as const) {
      const state = audioState(base, { mode, filterWidth: 500, cwPitch: 600 });
      expect(audioScopeCarrier(state, IC7300_CAPABILITIES)?.lower, `${mode} sideband`).toBe(lower);
      expect(audioScopePassband(state, IC7300_CAPABILITIES), `${mode} passband`).toEqual({ lowHz: 350, highHz: 850 });
    }
  });

  it.each([
    ['USB', 2400, { lowHz: 0, highHz: 2400 }],
    ['DATA-U', 1800, { lowHz: 0, highHz: 1800 }],
    ['LSB', 2400, { lowHz: 0, highHz: 2400 }],
    ['DATA-L', 1800, { lowHz: 0, highHz: 1800 }],
    ['AM', 6000, { lowHz: -3000, highHz: 3000 }],
    ['FM', 12000, { lowHz: -6000, highHz: 6000 }],
  ] as const)('maps %s', (mode, filterWidth, passband) => {
    expect(audioScopePassband(audioState(IC7300_STATE, { mode, filterWidth }), IC7300_CAPABILITIES)).toEqual(passband);
  });

  it('clips a filter wider than twice the pitch at the carrier, where the audio starts', () => {
    // IC-7300 CW: a 3600 Hz filter at a 600 Hz pitch passes audio 0..2400 Hz.
    expect(audioScopePassband(audioState(IC7300_STATE, { mode: 'CW', filterWidth: 3600, cwPitch: 600 }), IC7300_CAPABILITIES))
      .toEqual({ lowHz: 0, highHz: 2400 });
  });

  it('keeps the dial-centred band while the CW pitch is unread', () => {
    // The IC-7300 capture never observed cwPitch: the source keeps its legacy crop.
    const state = audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500 });
    expect(audioScopeCarrier(state, IC7300_CAPABILITIES)).toEqual({ carrierHz: 14188000, lower: false });
    expect(audioScopePassband(state, IC7300_CAPABILITIES)).toEqual({ lowHz: -250, highHz: 250 });
  });

  it('is unknown while the filter width or the carrier is unread', () => {
    expect(audioScopePassband(audioState(IC7300_STATE, { mode: 'CW', cwPitch: 600 }), IC7300_CAPABILITIES)).toBeNull();
    expect(audioScopePassband(audioState(FTX1_STATE, { mode: 'CW-U', filterWidth: 500, cwPitch: null }), FTX1_CAPABILITIES)).toBeNull();
    expect(audioScopePassband(null, IC7300_CAPABILITIES)).toBeNull();
  });

  it.each(STATIONS)('%s: the granted window is the passband plus a 1/8 margin per side', (_name, base, caps, cw) => {
    const cases = [
      [cw, { filterWidth: 500, cwPitch: 600 }, 0],
      ['USB', { filterWidth: 2400 }, 1200],
      ['LSB', { filterWidth: 2400 }, -1200],
      ['AM', { filterWidth: 6000 }, 0],
    ] as const;
    for (const [mode, patch, rfMidHz] of cases) {
      const state = audioState(base, { ...patch, mode });
      const passband = audioScopePassband(state, IC7300_CAPABILITIES)!;
      const { projection } = grantedFrame(state, caps, rfMidHz, null);
      const edges = [passband.lowHz, passband.highHz]
        .map((hz) => projection.zero + hz * projection.perHz).sort((a, b) => a - b);
      expect(edges[0], `${mode} low edge`).toBeCloseTo(0.1, 9);
      expect(edges[1], `${mode} high edge`).toBeCloseTo(0.9, 9);
    }
  });

  it.each(STATIONS)('%s: handed to the renderer, a tone on the pitch lands at the centre of the drawn outline', (_name, base, caps, cw, cwReverse) => {
    for (const mode of [cw, cwReverse]) {
      const state = audioState(base, { mode, filterWidth: 500, cwPitch: 600 });
      const { spanHz, projection, pixels } = grantedFrame(state, caps, 0, 600);
      const { strokes } = renderOnce(AXIS_W, AXIS_H, {
        pixels, bandwidth: spanHz, projection, passband: audioScopePassband(state, IC7300_CAPABILITIES), ...toAudioSpectrumProps(state, caps),
      });
      const edge = passbandEdge(strokes);
      expect(edge.bl, `${mode} low edge`).toBeCloseTo(AXIS_W * 0.1, 1);
      expect(edge.br, `${mode} high edge`).toBeCloseTo(AXIS_W * 0.9, 1);
      expect(Math.abs(tracePeakX(strokes) - AXIS_W / 2), `${mode} tone`).toBeLessThanOrEqual(2);
    }
  });
});

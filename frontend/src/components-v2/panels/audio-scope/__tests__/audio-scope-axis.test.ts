/**
 * MOR-5865 — the Audio Scope axis is the frame's own audio range, drawn to
 * scale, and the filter outline sits at the passband's observed audio edges:
 * CW pitch ± BW/2, from the observed pitch and width. Without an observed
 * edge nothing is outlined: SSB (the state carries no low/high cuts) and the
 * double-sideband modes show the whole audio range. A tone therefore peaks at
 * its own audio frequency, under its label where the axis has one, and the
 * labels never overlap.
 */
import { describe, expect, it } from 'vitest';
import type { SpectrumState } from '../audio-spectrum-renderer';
import { audioScopePassband } from '$lib/runtime/adapters/scope-adapter';
import { toAudioSpectrumProps } from '$lib/runtime/props/panel-props';
import type { Capabilities } from '$lib/types/capabilities';
import type { ScopeAudioProjection } from '$lib/runtime/scope-frame';
import {
  FTX1_CAPABILITIES,
  FTX1_STATE,
} from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';
import {
  IC7300_CAPABILITIES,
  IC7300_STATE,
} from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import {
  AXIS_H, AXIS_W, audioState, grantedFrame, hasOutline, labelHz, passbandEdge, renderOnce, ticks, tracePeakX, TRACE_STYLE,
  type AudioStatePatch,
} from './audio-scope-fixture';

/** `reverseLower`: whether the reverse CW name mirrors the axis. `CW-R` says only "the other side than normal" and the normal side is not observed (R3), so nothing is mirrored; `CW-L` names its side. */
const STATIONS = [
  { name: 'IC-7300', state: IC7300_STATE, caps: IC7300_CAPABILITIES, cw: 'CW', cwReverse: 'CW-R', reverseLower: false },
  { name: 'FTX-1', state: FTX1_STATE, caps: FTX1_CAPABILITIES, cw: 'CW-U', cwReverse: 'CW-L', reverseLower: true },
] as const;
type Station = (typeof STATIONS)[number];

/** One render of `station` in `patch` over the frame the server grants for it (`rfMidHz` from the dial). */
function draw(
  station: Station, patch: AudioStatePatch, rfMidHz: number, toneHz: number | null,
  size: readonly [number, number] = [AXIS_W, AXIS_H],
) {
  const radio = audioState(station.state, patch);
  const caps = station.caps as Capabilities;
  const { spanHz, projection, pixels } = grantedFrame(radio, caps, rfMidHz, toneHz);
  const state: SpectrumState = { pixels, bandwidth: spanHz, projection, passband: audioScopePassband(radio, caps), ...toAudioSpectrumProps(radio, caps) };
  const { strokes, texts } = renderOnce(size[0], size[1], state);
  return { strokes, texts, projection: projection as ScopeAudioProjection, width: size[0], height: size[1] };
}

/** The canvas column an audio frequency is drawn at on a frame's projection. */
const columnOf = (projection: ScopeAudioProjection, hz: number, width = AXIS_W): number => width * (projection.zero + hz * projection.perHz);

describe.each(STATIONS)('$name: the outline is drawn where the audio is (MOR-5865)', (station) => {
  const PITCH = 600, WIDTH = 500;
  /** The window is the passband plus a 1/8 margin per side. */
  const LOW = AXIS_W * 0.1, HIGH = AXIS_W * 0.9;

  it.each([
    ['normal side', 'cw', false],
    ['reverse side', 'cwReverse', station.reverseLower],
  ] as const)('CW, %s: a tone on the pitch sits at the centre of the drawn passband, under the pitch label', (_side, key, mirrored) => {
    const patch = { mode: station[key], filterWidth: WIDTH, cwPitch: PITCH };
    const { strokes, texts } = draw(station, patch, 0, PITCH);
    const edge = passbandEdge(strokes);
    expect(edge.bl).toBeCloseTo(LOW, 1);
    expect(edge.br).toBeCloseTo(HIGH, 1);
    const peakX = tracePeakX(strokes);
    expect(Math.abs(peakX - AXIS_W / 2)).toBeLessThanOrEqual(2);
    const label = texts.find((entry) => entry.text === '600');
    expect(label).toBeDefined();
    expect(Math.abs(label!.x - peakX)).toBeLessThanOrEqual(2);
    // Nothing is drawn as "0..BW": the axis starts above 300 Hz.
    expect(labelHz(ticks(texts, AXIS_H)[0].text)).toBeGreaterThanOrEqual(300);

    // A station 100 Hz off the pitch is 100 Hz to the right on a normal side
    // and to the left on a mirrored one, the way the set demodulates it.
    const off = draw(station, patch, 0, PITCH + 100);
    const far = passbandEdge(off.strokes);
    const offset = tracePeakX(off.strokes) - (far.bl + far.br) / 2;
    expect(Math.abs(Math.abs(offset) - AXIS_W * 0.16)).toBeLessThanOrEqual(2);
    expect(Math.sign(offset)).toBe(mirrored ? -1 : 1);
    const labels = ticks(off.texts, AXIS_H).map((tick) => labelHz(tick.text));
    expect(labels.every((hz, index) => index === 0 || (mirrored ? hz < labels[index - 1] : hz > labels[index - 1]))).toBe(true);
  });

  it.each([
    ['USB', 12000, false],
    ['LSB', -12000, true],
  ] as const)('%s: no outline without observed cuts; the whole audio range, the tone at its own frequency', (mode, rfMidHz, mirrored) => {
    const patch = { mode, filterWidth: 2400 };
    const tone = draw(station, patch, rfMidHz, 1200);
    // R2: the state carries no low/high filter cuts, so "0..BW" is not
    // invented as an outline; the server crops nothing either.
    expect(hasOutline(tone.strokes)).toBe(false);
    expect(Math.abs(tracePeakX(tone.strokes) - columnOf(tone.projection, 1200))).toBeLessThanOrEqual(2);
    expect(ticks(tone.texts, AXIS_H).map((tick) => labelHz(tick.text)))
      .toEqual(mirrored ? [20000, 15000, 10000, 5000] : [5000, 10000, 15000, 20000]);
    // 1800 Hz is right of 1200 Hz on USB and left of it on LSB.
    const upper = draw(station, patch, rfMidHz, 1800);
    expect(Math.sign(tracePeakX(upper.strokes) - tracePeakX(tone.strokes))).toBe(mirrored ? -1 : 1);
  });

  // 2600 Hz is inside the IC-705's 2.4 kHz filter (300..2700 Hz); the old
  // 0..BW crop threw it away on both sidebands.
  it.each([500, 1000, 1500, 2000, 2600])('USB and LSB: a %i Hz tone is kept and peaks at its own audio frequency', (toneHz) => {
    for (const [mode, rfMidHz] of [['USB', 12000], ['LSB', -12000]] as const) {
      const { strokes, projection } = draw(station, { mode, filterWidth: 2400 }, rfMidHz, toneHz);
      const expected = columnOf(projection, toneHz);
      expect(expected, `${mode} ${toneHz} Hz in the frame`).toBeGreaterThan(0);
      expect(expected, `${mode} ${toneHz} Hz in the frame`).toBeLessThan(AXIS_W);
      expect(Math.abs(tracePeakX(strokes) - expected)).toBeLessThanOrEqual(2);
    }
  });
});

describe('labels stay readable at any width (MOR-5865)', () => {
  /** Advance of a 9 px system-ui glyph, wider than any digit or sign. */
  const GLYPH_PX = 5.5;
  /** [name, station, patch, the view's RF midpoint from the dial, whole audio range] */
  const cases = [
    ['CW 500 Hz at a 600 Hz pitch', STATIONS[0], { mode: 'CW', filterWidth: 500, cwPitch: 600 }, 0, false],
    ['CW 50 Hz at a 600 Hz pitch', STATIONS[0], { mode: 'CW', filterWidth: 50, cwPitch: 600 }, 0, false],
    ['USB 2.4 kHz, the whole audio range', STATIONS[0], { mode: 'USB', filterWidth: 2400 }, 12000, true],
    ['AM 6 kHz, the whole audio range', STATIONS[1], { mode: 'AM', filterWidth: 6000 }, 0, true],
    ['FM 12 kHz, the whole audio range', STATIONS[0], { mode: 'FM', filterWidth: 12000 }, 0, true],
  ] as const;

  it.each(cases)('%s: no two labels overlap and none is cut off', (_name, station, patch, rfMidHz, wholeRange) => {
    for (const size of [[180, 90], [260, 130], [AXIS_W, AXIS_H]] as const) {
      const width = size[0];
      const { texts, height } = draw(station, patch, rfMidHz, null, size);
      const labels = ticks(texts, height);
      // The whole range at 180 px fits few labels ("0" alone across ±24 kHz):
      // "−20k" is 24 px wide at 7.5 px from the edge, so it is left out rather
      // than cut off.
      expect(labels.length, `${width} px: tick count`).toBeGreaterThanOrEqual(wholeRange ? 1 : 3);
      labels.forEach((tick, index) => {
        const half = tick.text.length * GLYPH_PX / 2;
        expect(tick.x - half, `${width} px: "${tick.text}" left edge`).toBeGreaterThanOrEqual(0);
        expect(tick.x + half, `${width} px: "${tick.text}" right edge`).toBeLessThanOrEqual(width);
        if (index > 0) {
          const gap = tick.x - labels[index - 1].x - (tick.text.length + labels[index - 1].text.length) * GLYPH_PX / 2;
          expect(gap, `${width} px: "${labels[index - 1].text}" to "${tick.text}"`).toBeGreaterThanOrEqual(2);
        }
      });
    }
  });

  // The window is the pitch ± (half the width + a 1/8 margin): 10, 20 and
  // 20 Hz steps over the three, with the pitch a labelled tick in the middle.
  it.each([
    [50, ['570', '580', '590', '600', '610', '620', '630']],
    [100, ['560', '580', '600', '620', '640']],
    [150, ['520', '540', '560', '580', '600', '620', '640', '660', '680']],
  ] as const)('a %i Hz CW filter keeps a fine axis over its own window', (filterWidth, labels) => {
    const { texts } = draw(STATIONS[0], { mode: 'CW', filterWidth, cwPitch: 600 }, 0, 600);
    expect(ticks(texts, AXIS_H).map((tick) => tick.text)).toEqual(labels);
  });
});

describe('double-sideband modes (MOR-5865)', () => {
  /** The whole PCM range at 400 px: 5 kHz steps from −20 kHz to +20 kHz. */
  const WHOLE_RANGE_LABELS = ['−20k', '−15k', '−10k', '−5k', '0', '5k', '10k', '15k', '20k'];

  it('AM on the FTX-1: the whole audio range, no outline; a tone peaks under its label', () => {
    const { strokes, texts } = draw(STATIONS[1], { mode: 'AM', filterWidth: 6000 }, 0, 5000);
    // R5: a 6 kHz IF filter is not "±3 kHz of audio"; the frame is the whole
    // audio range and nothing is outlined.
    expect(hasOutline(strokes)).toBe(false);
    expect(ticks(texts, AXIS_H).map((tick) => tick.text)).toEqual(WHOLE_RANGE_LABELS);
    const label = texts.find((entry) => entry.text === '5k');
    expect(label).toBeDefined();
    expect(Math.abs(label!.x - tracePeakX(strokes))).toBeLessThanOrEqual(2);
  });

  it('FM on the IC-7300: the axis names the whole audio range, not the IF width', () => {
    const { strokes, texts } = draw(STATIONS[0], { mode: 'FM', filterWidth: 12000 }, 0, null);
    expect(strokes.some((stroke) => stroke.style === TRACE_STYLE)).toBe(true);
    expect(hasOutline(strokes)).toBe(false);
    expect(ticks(texts, AXIS_H).map((tick) => tick.text)).toEqual(WHOLE_RANGE_LABELS);
  });

  // The resolution acceptance (distinct bins across the passband) is pinned on
  // the real server grant: RadioLayout.audio-fft.component.test.ts, replaying
  // tests/test_audio_scope_passband_replay.py.
});

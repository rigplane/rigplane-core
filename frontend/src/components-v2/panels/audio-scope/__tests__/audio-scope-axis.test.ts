/**
 * MOR-5865 — the Audio Scope axis is the frame's own audio range, drawn to
 * scale, and the filter outline sits at the passband's real audio edges: CW
 * pitch ± BW/2 (reverse mirrored), 0..BW for SSB, ±BW/2 for AM/FM. A tone
 * therefore peaks under its own label, and the labels never overlap.
 */
import { describe, expect, it } from 'vitest';
import type { SpectrumState } from '../audio-spectrum-renderer';
import { toAudioSpectrumProps } from '$lib/runtime/props/panel-props';
import type { Capabilities } from '$lib/types/capabilities';
import {
  FTX1_CAPABILITIES,
  FTX1_STATE,
} from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';
import {
  IC7300_CAPABILITIES,
  IC7300_STATE,
} from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import {
  AXIS_H, AXIS_W, audioState, grantedFrame, labelHz, passbandEdge, renderOnce, ticks, tracePeakX,
  type AudioStatePatch,
} from './audio-scope-fixture';

interface Passband { lowHz: number; highHz: number }

const STATIONS = [
  { name: 'IC-7300', state: IC7300_STATE, caps: IC7300_CAPABILITIES, cw: 'CW', cwReverse: 'CW-R' },
  { name: 'FTX-1', state: FTX1_STATE, caps: FTX1_CAPABILITIES, cw: 'CW-U', cwReverse: 'CW-L' },
] as const;
type Station = (typeof STATIONS)[number];

/** One render of `station` in `patch` over the frame the server grants for it. */
function draw(
  station: Station, patch: AudioStatePatch, passband: Passband, rfMidHz: number, toneHz: number | null,
  size: readonly [number, number] = [AXIS_W, AXIS_H],
) {
  const radio = audioState(station.state, patch);
  const caps = station.caps as Capabilities;
  const { spanHz, projection, pixels } = grantedFrame(radio, caps, rfMidHz, toneHz);
  const state: SpectrumState = { pixels, bandwidth: spanHz, projection, passband, ...toAudioSpectrumProps(radio, caps) };
  const { strokes, texts } = renderOnce(size[0], size[1], state);
  return { strokes, texts, width: size[0], height: size[1] };
}

describe.each(STATIONS)('$name: the passband is drawn where the audio is (MOR-5865)', (station) => {
  const PITCH = 600, WIDTH = 500;
  const cwPassband: Passband = { lowHz: 350, highHz: 850 };
  /** The window is the passband plus a 1/8 margin per side. */
  const LOW = AXIS_W * 0.1, HIGH = AXIS_W * 0.9;

  it.each([
    ['normal side', 'cw', false],
    ['reverse side', 'cwReverse', true],
  ] as const)('CW, %s: a tone on the pitch sits at the centre of the drawn passband, under the pitch label', (_side, key, mirrored) => {
    const patch = { mode: station[key], filterWidth: WIDTH, cwPitch: PITCH };
    const { strokes, texts } = draw(station, patch, cwPassband, 0, PITCH);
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

    // A station 100 Hz off the pitch is 100 Hz to the right on the normal
    // side and to the left on the reverse side, the way the set demodulates it.
    const off = draw(station, patch, cwPassband, 0, PITCH + 100);
    const far = passbandEdge(off.strokes);
    const offset = tracePeakX(off.strokes) - (far.bl + far.br) / 2;
    expect(Math.abs(Math.abs(offset) - AXIS_W * 0.16)).toBeLessThanOrEqual(2);
    expect(Math.sign(offset)).toBe(mirrored ? -1 : 1);
    const labels = ticks(off.texts, AXIS_H).map((tick) => labelHz(tick.text));
    expect(labels.every((hz, index) => index === 0 || (mirrored ? hz < labels[index - 1] : hz > labels[index - 1]))).toBe(true);
  });

  it.each([
    ['USB', false],
    ['LSB', true],
  ] as const)('%s: a tone at mid-passband sits at the centre of the drawn passband', (mode, mirrored) => {
    const ssb: Passband = { lowHz: 0, highHz: 2400 };
    const { strokes } = draw(station, { mode, filterWidth: 2400 }, ssb, mirrored ? -1200 : 1200, 1200);
    const edge = passbandEdge(strokes);
    expect(edge.bl).toBeCloseTo(LOW, 1);
    expect(edge.br).toBeCloseTo(HIGH, 1);
    expect(Math.abs(tracePeakX(strokes) - AXIS_W / 2)).toBeLessThanOrEqual(2);
    // 1800 Hz is right of centre on USB and left of it on LSB.
    const upper = draw(station, { mode, filterWidth: 2400 }, ssb, mirrored ? -1200 : 1200, 1800);
    expect(Math.sign(tracePeakX(upper.strokes) - AXIS_W / 2)).toBe(mirrored ? -1 : 1);
  });

  it.each([500, 1000, 1500, 2000])('USB and LSB: a %i Hz tone peaks under its own label', (toneHz) => {
    for (const [mode, rfMidHz] of [['USB', 1200], ['LSB', -1200]] as const) {
      const { strokes, texts } = draw(station, { mode, filterWidth: 2400 }, { lowHz: 0, highHz: 2400 }, rfMidHz, toneHz);
      const own = texts.find((entry) => entry.y === AXIS_H - 3 && labelHz(entry.text) === toneHz);
      expect(own, `${mode} ${toneHz} Hz label`).toBeDefined();
      expect(Math.abs(own!.x - tracePeakX(strokes))).toBeLessThanOrEqual(2);
    }
  });
});

describe('labels stay readable at any width (MOR-5865)', () => {
  /** Advance of a 9 px system-ui glyph, wider than any digit or sign. */
  const GLYPH_PX = 5.5;
  const cases = [
    ['CW 500 Hz at a 600 Hz pitch', STATIONS[0], { mode: 'CW', filterWidth: 500, cwPitch: 600 }, { lowHz: 350, highHz: 850 }, 0],
    ['CW 50 Hz at a 600 Hz pitch', STATIONS[0], { mode: 'CW', filterWidth: 50, cwPitch: 600 }, { lowHz: 575, highHz: 625 }, 0],
    ['USB 2.4 kHz', STATIONS[0], { mode: 'USB', filterWidth: 2400 }, { lowHz: 0, highHz: 2400 }, 1200],
    ['AM 6 kHz', STATIONS[1], { mode: 'AM', filterWidth: 6000 }, { lowHz: -3000, highHz: 3000 }, 0],
    ['FM 12 kHz', STATIONS[0], { mode: 'FM', filterWidth: 12000 }, { lowHz: -6000, highHz: 6000 }, 0],
  ] as const;

  it.each(cases)('%s: no two labels overlap and none is cut off', (_name, station, patch, passband, rfMidHz) => {
    for (const size of [[180, 90], [260, 130], [AXIS_W, AXIS_H]] as const) {
      const width = size[0];
      const { texts, height } = draw(station, patch, passband, rfMidHz, null, size);
      const labels = ticks(texts, height);
      expect(labels.length, `${width} px: tick count`).toBeGreaterThanOrEqual(3);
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

  // The window is each passband plus a 1/8 margin per side: 160 Hz lies in
  // the 150 Hz filter's margin.
  it.each([
    [50, ['0', '10', '20', '30', '40', '50']],
    [100, ['0', '20', '40', '60', '80', '100']],
    [150, ['0', '20', '40', '60', '80', '100', '120', '140', '160']],
  ] as const)('a %i Hz filter keeps a fine axis over its own window', (filterWidth, labels) => {
    const { texts } = draw(STATIONS[0], { mode: 'USB', filterWidth }, { lowHz: 0, highHz: filterWidth }, filterWidth / 2, null);
    expect(ticks(texts, AXIS_H).map((tick) => tick.text)).toEqual(labels);
  });
});

describe('double-sideband modes (MOR-5865)', () => {
  it('AM on the FTX-1: the outline spans ±BW/2 and a tone peaks under its label', () => {
    const { strokes, texts } = draw(STATIONS[1], { mode: 'AM', filterWidth: 6000 }, { lowHz: -3000, highHz: 3000 }, 0, 2000);
    const edge = passbandEdge(strokes);
    expect(edge.bl).toBeCloseTo(AXIS_W * 0.1, 1);
    expect(edge.br).toBeCloseTo(AXIS_W * 0.9, 1);
    const label = texts.find((entry) => entry.text === '2k');
    expect(label).toBeDefined();
    expect(Math.abs(label!.x - tracePeakX(strokes))).toBeLessThanOrEqual(2);
    expect(ticks(texts, AXIS_H).map((tick) => tick.text)).toContain('−2k');
  });

  it('FM on the IC-7300: the axis names the passband, not twice its width', () => {
    const { strokes, texts } = draw(STATIONS[0], { mode: 'FM', filterWidth: 12000 }, { lowHz: -6000, highHz: 6000 }, 0, null);
    expect(strokes.some((stroke) => stroke.style === 'rgba(0, 220, 220, 0.9)')).toBe(true);
    const labels = ticks(texts, AXIS_H).map((tick) => tick.text);
    expect(labels).toEqual(expect.arrayContaining(['−6k', '0', '6k']));
    expect(labels).not.toContain('12k');
  });

  // The resolution acceptance (distinct bins across the passband) is pinned on
  // the real server grant: RadioLayout.audio-fft.component.test.ts, replaying
  // tests/test_audio_scope_passband_replay.py.
});

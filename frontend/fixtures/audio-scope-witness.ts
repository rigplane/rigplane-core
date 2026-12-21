/**
 * Renderer witness for real server audio scope frames (MOR-5985).
 *
 * Loads a `.bin` v2 scope frame (URL param `frame`), parses it with the
 * production `parseCurrentScopeFrame` and draws it with the product
 * renderer `renderAudioSpectrum`. Radio state comes from URL params:
 * mode, filter width, CW pitch, IF shift, PBT inner/outer raw, notch
 * on/freq, contour level/freq, plus canvas `w`/`h` (DPR 1).
 */
import { parseCurrentScopeFrame } from '../src/lib/runtime/scope-frame';
import { audioScopeDisplayWindow, audioScopePassband, audioScopeToneMarkers, audioScopeWindow } from '../src/lib/runtime/adapters/scope-adapter';
import { t } from '../src/lib/i18n';
import type { ServerState } from '../src/lib/types/state';
import type { Capabilities } from '../src/lib/types/capabilities';
import {
  AudioSpectrumRendererState,
  renderAudioSpectrum,
  type SpectrumState,
} from '../src/components-v2/panels/audio-scope/audio-spectrum-renderer';

declare global {
  interface Window {
    __audioWitness?: { ok: boolean; reason?: string; peak?: number; view?: number[] };
  }
}

const params = new URLSearchParams(location.search);
const num = (key: string, fallback: number) => {
  const value = Number(params.get(key));
  return Number.isFinite(value) && params.has(key) ? value : fallback;
};

async function main(): Promise<void> {
  const canvas = document.getElementById('scope') as HTMLCanvasElement;
  const width = num('w', 520);
  const height = num('h', 240);
  canvas.width = width;
  canvas.height = height;
  canvas.style.width = `${width}px`;
  canvas.style.height = `${height}px`;

  const frameUrl = params.get('frame');
  if (!frameUrl) { window.__audioWitness = { ok: false, reason: 'no frame param' }; return; }
  const buffer = await (await fetch(frameUrl)).arrayBuffer();
  const parsed = parseCurrentScopeFrame(buffer, { source: 'audio_fft', sourceId: 'audio_fft', epoch: 0 });
  if (!parsed.ok) { window.__audioWitness = { ok: false, reason: parsed.reason }; return; }
  const frame = parsed.frame;
  if (!frame.pixels) { window.__audioWitness = { ok: false, reason: 'no pixels' }; return; }

  const mode = (params.get('mode') ?? 'USB').toUpperCase();
  const filterWidth = num('filterWidth', 2700);
  const pitch = num('cwPitch', 600);
  const ifShift = num('ifShift', 0);
  const observed = { observed: true, freshness: 'fresh', availability: 'available' };
  const radioState = {
    main: { freqHz: num('freqHz', 7100000), mode, filterWidth, ifShift },
    cwPitch: pitch,
    fieldStatus: Object.fromEntries(
      ['main.freqHz', 'main.mode', 'main.filterWidth', 'main.ifShift', 'cwPitch']
        .map((path) => [path, observed]),
    ),
  } as unknown as ServerState;
  const caps = { audioConfig: { sampleRate: 48000 }, capabilities: ['if_shift'] } as Capabilities;
  const label = document.getElementById('edges-not-reported')!;
  const labelKey = 'core.scope.filterEdgesNotReported';
  const labelText = t(labelKey);
  const edgesUnknown = audioScopeWindow(radioState, caps)?.outline === null
    && labelText !== labelKey && !labelText.includes(`missing:${labelKey}`);
  // The product renderer draws the label itself now (MOR-5985 step 11); an
  // older renderer ignores the field, and the old code has no such label.
  label.hidden = true;
  const axis = frame.audioAxis;
  const span = frame.viewEndHz - frame.viewStartHz;
  const projection = axis && span > 0 ? {
    zero: (axis.carrierHz - frame.viewStartHz) / span,
    perHz: (axis.lower ? -1 : 1) / span,
    spanHz: axis.lower ? axis.carrierHz - frame.viewStartHz : frame.viewEndHz - axis.carrierHz,
  } : null;
  const state: SpectrumState & { edgesLabel?: string | null } = {
    edgesLabel: edgesUnknown ? labelText : null,
    projection,
    pixels: frame.pixels,
    bandwidth: span,
    filterWidth,
    filterWidthMax: 4000,
    ifShift,
    pbtInner: num('pbtInner', 128),
    pbtOuter: num('pbtOuter', 128),
    ...(params.has('pbtInner') || params.has('pbtOuter')
      ? { pbtRange: { rawCenter: 128, displayMin: -2000, displayMax: 2000 }, pbtStepHz: 50 }
      : {}),
    manualNotch: params.get('notch') === 'on',
    notchFreq: num('notchHz', 1200),
    ...(params.get('notch') === 'on'
      ? { notchFreqDomain: { min: 0, max: filterWidth, step: 1, origin: 0 } }
      : {}),
    contour: num('contour', 0),
    contourFreq: num('contourFreq', 128),
    passband: audioScopePassband(radioState, caps),
    tones: audioScopeToneMarkers(radioState, caps),
    display: audioScopeDisplayWindow(radioState, caps),
  };
  const ctx = canvas.getContext('2d');
  if (!ctx) { window.__audioWitness = { ok: false, reason: 'no 2d context' }; return; }
  const rendererState = new AudioSpectrumRendererState();
  // The live panel converges the temporal smoothing over successive frames;
  // draw the one captured frame repeatedly so the trace settles the same way.
  for (let i = 0; i < 8; i += 1) renderAudioSpectrum(ctx, width, height, state, rendererState);
  window.__audioWitness = {
    ok: true,
    peak: Math.max(...frame.pixels),
    view: [frame.viewStartHz, frame.viewEndHz],
  };
}

main().catch((error) => {
  window.__audioWitness = { ok: false, reason: String(error) };
});

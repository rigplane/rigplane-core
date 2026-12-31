/**
 * MOR-6492 — is there a steady carrier on a channel, in the scope lines the
 * page already receives? Levels are steps on the 0..80 scale of
 * `noise-floor.ts`.
 */
import { trackLevels } from '../renderers/noise-floor';
import type { ScopeFrame } from './scope-frame';
import type { ScopeStream } from './scope-stream';

export const CARRIER_WINDOW_MS = 4_000;
/** The carrier counts as gone after this long without a usable line. */
export const CARRIER_LOST_MS = 2_000;
const MIN_LINES = 8;
/** Share of the window's lines that must show the carrier: to appear, to stay. */
const APPEAR_SHARE = 0.9;
const STAY_SHARE = 0.7;
const MAX_OFFSET_HZ = 200;
/** Coarser lines cannot place a carrier; a 200 kHz span on 475 points can (421 Hz). */
const MAX_POINT_HZ = 425;
const NEIGHBOURHOOD_HZ = 1_200;
const MAX_WIDTH_HZ = 700;
/** An IC-705 draws a carrier three points wide (`native-frame-width.test.ts`). */
const MAX_WIDTH_POINTS = 4;
const ABOVE_FLOOR = 12;
const ABOVE_NEIGHBOURS = 6;

/** Steps above the noise of a lone narrow peak on the channel, 0 without one, null when the line cannot tell. */
function carrierStrength(frame: ScopeFrame, channelHz: number): number | null {
  const { pixels, viewStartHz, viewEndHz } = frame;
  if (frame.source === 'audio_fft' || frame.outOfRange || !pixels?.length) return null;
  const pointHz = (viewEndHz - viewStartHz) / pixels.length;
  if (!(pointHz > 0 && pointHz <= MAX_POINT_HZ)) return null;
  const reachHz = Math.max(NEIGHBOURHOOD_HZ, MAX_WIDTH_POINTS * pointHz);
  if (channelHz - reachHz < Math.max(viewStartHz, frame.coverageStartHz)
    || channelHz + reachHz > Math.min(viewEndHz, frame.coverageEndHz)) return null;

  const amplitudeMax = Math.max(1, frame.levels?.levelMax ?? 80);
  const level = (i: number) => Math.min(pixels[i], amplitudeMax) * 80 / amplitudeMax;
  const channel = (channelHz - viewStartHz) / pointHz - 0.5;
  const offset = Math.max(MAX_OFFSET_HZ / pointHz, 0.5);
  const first = Math.ceil(channel - reachHz / pointHz);
  const last = Math.floor(channel + reachHz / pointHz);
  let peak = first;
  for (let i = first; i <= last; i += 1) if (level(i) > level(peak)) peak = i;
  const near = level(peak) - ABOVE_NEIGHBOURS;
  let low = peak, high = peak;
  while (low > first && level(low - 1) > near) low -= 1;
  while (high < last && level(high + 1) > near) high += 1;
  if (high - low + 1 > Math.max(MAX_WIDTH_POINTS, MAX_WIDTH_HZ / pointHz)
    || Math.abs((low + high) / 2 - channel) > offset) return 0;
  for (let i = first; i <= last; i += 1) if ((i < low || i > high) && level(i) > near) return 0;

  const { floor } = trackLevels(null, pixels, 0, {
    amplitudeMax, sampleStartHz: viewStartHz, sampleSpanHz: viewEndHz - viewStartHz,
    coverage: { startHz: frame.coverageStartHz, endHz: frame.coverageEndHz },
  });
  const strength = level(peak) - floor;
  return strength >= ABOVE_FLOOR ? strength : 0;
}

/**
 * Report when a steady carrier appears on `channelHz` and when it goes. Only
 * listens: it asks the server for no lines. Keyed or voiced signals fail the
 * share of lines. Returns the function that stops the watch.
 *
 * The shared stream delivers one sink the lines of every subscribed slot, so
 * the watch follows the panorama's own selection (`selectedSlot`): lines of
 * any other slot are ignored, and a slot or session change drops the
 * accumulated window (MOR-6492). Resets and staleness arrive on the stream's
 * own `geometry` — `null` when the panorama is reset under the watch, `stale`
 * once its lines stop — so the window drops at once instead of waiting for
 * the next frame. The countdown below is only for the case the stream keeps
 * flowing but its lines cannot measure the channel (a span too coarse to
 * place a carrier, an audio FFT, out of range): arriving lines keep re-arming
 * the stream-silence timer, while `CARRIER_LOST_MS` without one usable line
 * drops the window on its own count.
 */
export function watchCarrier(
  stream: Pick<ScopeStream, 'subscribe' | 'selectedSlot' | 'sessionEpoch' | 'geometry'>,
  channelHz: number,
  { transmitting, onChange }: { transmitting: () => boolean; onChange: (present: boolean) => void },
): () => void {
  let lines: { at: number; strength: number }[] = [];
  let since = 0;
  let present = false;
  let lastUsableAt = 0;
  let silence: ReturnType<typeof setTimeout> | undefined;
  let watchedSlot: string | null = stream.selectedSlot;
  let watchedEpoch: number = stream.sessionEpoch;

  const report = (next: boolean) => { if (next !== present) { present = next; onChange(next); } };
  const forget = () => { lines = []; report(false); };

  const unsubscribeFrames = stream.subscribe((frame, slotKey) => {
    // The panorama moved on (or the session restarted under it): the old
    // lines belong to another picture — drop them, then follow the new one.
    // The geometry subscription below already dropped them when the stream
    // reset; this stays as the backstop for a stream that never publishes.
    if (stream.selectedSlot !== watchedSlot || stream.sessionEpoch !== watchedEpoch) {
      watchedSlot = stream.selectedSlot;
      watchedEpoch = stream.sessionEpoch;
      forget();
    }
    if (slotKey !== stream.selectedSlot) return;
    if (transmitting()) { forget(); return; }
    // The stream is alive: its own staleness reporting owns stream silence.
    clearTimeout(silence);
    silence = setTimeout(forget, CARRIER_LOST_MS);
    const strength = carrierStrength(frame, channelHz);
    if (strength === null) {
      if (lines.length > 0 && performance.now() - lastUsableAt >= CARRIER_LOST_MS) forget();
      return;
    }
    const at = performance.now();
    lastUsableAt = at;
    if (lines.length === 0) since = at;
    lines = [...lines.filter((line) => at - line.at < CARRIER_WINDOW_MS), { at, strength }];
    // A fading carrier reads weaker on some lines (15..56 steps above the
    // floor across the real 40 m recording); every line above the floor
    // counts the same. Keyed and voiced signals still fail the share itself.
    const share = lines.filter((line) => line.strength > 0).length / lines.length;
    report(present ? share >= STAY_SHARE
      : lines.length >= MIN_LINES && at - since >= CARRIER_WINDOW_MS && share >= APPEAR_SHARE);
  });
  const unsubscribeGeometry = stream.geometry.subscribe((geometry) => {
    if (geometry === null || geometry.freshness === 'stale') forget();
  });
  return () => { clearTimeout(silence); unsubscribeFrames(); unsubscribeGeometry(); };
}

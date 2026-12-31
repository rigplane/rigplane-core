/**
 * MOR-6492 — a broadcast carrier in the panorama lines.
 *
 * Lines from real radios (IC-705, live antenna), as the server sent them:
 * - `ic705_air_20m_ref±10.frames`, `ic705_bench_antenna_20s.frames`: 20-30 s
 *   of the 20 m band with SSB stations, 100 kHz span;
 * - `ic705-native-475-7074.frames`: three separate lines, 200 kHz span. Only
 *   the first has a narrow signal at 7.0454 MHz.
 * - `ic705_air_40m_{carrier_7290,ssb_7268,empty_7255}.frames`: 6 s each of
 *   the 40 m band at ~20 lines/s, 100 kHz span, 475 points — a broadcast
 *   carrier on 7.290 MHz, amateur SSB voices around 7.268 MHz, and an empty
 *   channel on 7.255 MHz.
 *
 * The steady carrier below is that one recorded 20 m line REPEATED, and the
 * CW signal is SYNTHETIC: the recorded lines with and without the signal,
 * switched in Morse rhythm.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ScopeFrame } from '../scope-frame';
import { CARRIER_LOST_MS, CARRIER_WINDOW_MS, watchCarrier } from '../carrier-watch';
import { loadRecordedScopeLines } from './scope-wire-fixture';

const LINE_MS = 242; // tests/fixtures/ic705/scope_cadence.json, USB median

const air = (name: string) => loadRecordedScopeLines(`../tests/fixtures/scope-wire/${name}.frames`);
const [withSignal, withoutSignal] = loadRecordedScopeLines('src/lib/renderers/__tests__/fixtures/ic705-native-475-7074.frames');
/** Centre of points 168-170 of the first line. */
const CHANNEL_HZ = 7_045_368;

describe('watchCarrier (MOR-6492)', () => {
  let sink: ((frame: ScopeFrame, slotKey: string) => void) | null = null;
  let transmitting = false;
  const changes: boolean[] = [];
  let stop = () => {};
  const geometryListeners = new Set<(geometry: { freshness: string } | null) => void>();
  const stream = {
    subscribe: (next: (frame: ScopeFrame, slotKey: string) => void) => {
      sink = next;
      return () => { sink = null; };
    },
    geometry: {
      subscribe: (run: (geometry: { freshness: string } | null) => void) => {
        geometryListeners.add(run);
        run(null);
        return () => { geometryListeners.delete(run); };
      },
    },
    selectedSlot: 'radio:0' as string | null,
    sessionEpoch: 1,
  };
  const publishGeometry = (geometry: { freshness: string } | null): void => {
    for (const run of [...geometryListeners]) run(geometry);
  };

  function watch(channelHz: number): void {
    stop();
    changes.length = 0;
    geometryListeners.clear();
    stream.selectedSlot = 'radio:0';
    stream.sessionEpoch = 1;
    stop = watchCarrier(stream, channelHz,
      { transmitting: () => transmitting, onChange: (present) => changes.push(present) },
    );
  }

  function play(frames: readonly ScopeFrame[], lineMs = LINE_MS, slot = 'radio:0'): void {
    for (const frame of frames) {
      sink!(frame, slot);
      vi.advanceTimersByTime(lineMs);
    }
  }

  const steady = (seconds: number) => Array<ScopeFrame>(Math.ceil(seconds * 1000 / LINE_MS)).fill(withSignal);

  beforeEach(() => { vi.useFakeTimers(); transmitting = false; });
  afterEach(() => { stop(); stop = () => {}; vi.useRealTimers(); });

  it('reports a steady carrier on the channel, only after the whole window', () => {
    watch(CHANNEL_HZ);
    play(steady((CARRIER_WINDOW_MS - 2 * LINE_MS) / 1000));
    expect(changes).toEqual([]);
    play(steady(1));
    expect(changes).toEqual([true]);
  });

  it.each([-1_000, -500, 500, 1_000])('ignores a carrier %d Hz off the channel', (offsetHz) => {
    watch(CHANNEL_HZ + offsetHz);
    play(steady(10));
    expect(changes).toEqual([]);
  });

  it('ignores a CW signal on the channel (synthetic keying of recorded lines)', () => {
    // "CQ CQ DE" as 1 = key down, 0 = key up, one digit per Morse unit.
    const cq = '1110101110100011101110101110000000';
    const keyed = (cq.repeat(2) + '1110101000100000000').repeat(6);
    for (const unitMs of [48, 60, 100]) {
      for (const lineMs of [27, LINE_MS]) {
        const count = Math.floor(keyed.length * unitMs / lineMs);
        watch(CHANNEL_HZ);
        play(Array.from({ length: count }, (_, i) =>
          (keyed[Math.floor(i * lineMs / unitMs)] === '1' ? withSignal! : withoutSignal!)), lineMs);
        expect(changes, `${unitMs} ms units, a line every ${lineMs} ms`).toEqual([]);
      }
    }
  });

  it('ignores an SSB station whose suppressed carrier is on 7.270 MHz LSB', () => {
    // The recorded USB station at 14.3641 MHz, mirrored and moved to 7.270 LSB.
    const dialHz = 14_364_100;
    const moved = (hz: number) => 7_270_000 - (hz - dialHz);
    const lines = air('ic705_air_20m_ref-10').map((frame) => ({
      ...frame,
      viewStartHz: moved(frame.viewEndHz), viewEndHz: moved(frame.viewStartHz),
      coverageStartHz: moved(frame.coverageEndHz), coverageEndHz: moved(frame.coverageStartHz),
      pixels: Uint8Array.from(frame.pixels!).reverse(),
    }));
    for (let channelHz = 7_265_000; channelHz <= 7_272_000; channelHz += 100) {
      watch(channelHz);
      play(lines);
      expect(changes, `${channelHz} Hz`).toEqual([]);
    }
  });

  it.each(['ic705_air_20m_ref-10', 'ic705_air_20m_ref+10', 'ic705_bench_antenna_20s'])(
    'finds no carrier anywhere in %s', (name) => {
      const lines = air(name);
      for (let hz = lines[0]!.viewStartHz + 2_000; hz < lines[0]!.viewEndHz - 2_000; hz += 1_000) {
        watch(hz);
        play(lines);
        expect(changes, `${hz} Hz`).toEqual([]);
      }
    },
    30_000,
  );

  // Real IC-705 recordings: 120 lines in ~6.05 s each (the .json sidecars),
  // replayed at the recorded line rate through the product's own decoder.
  const LINE_40M_MS = 50;
  const carrier40m = air('ic705_air_40m_carrier_7290');
  const ssb40m = air('ic705_air_40m_ssb_7268');
  const empty40m = air('ic705_air_40m_empty_7255');

  it('reports the broadcast carrier on 7.290 MHz, only after the whole window', () => {
    watch(7_290_000);
    play(carrier40m.slice(0, 80), LINE_40M_MS);
    expect(changes).toEqual([]);
    play(carrier40m.slice(80), LINE_40M_MS);
    expect(changes).toEqual([true]);
  });

  it.each([7_268_000, 7_270_000])('finds no carrier on the SSB channel at %d Hz', (channelHz) => {
    watch(channelHz);
    play(ssb40m, LINE_40M_MS);
    expect(changes).toEqual([]);
  });

  it('finds no carrier on the empty channel at 7.255 MHz', () => {
    watch(7_255_000);
    play(empty40m, LINE_40M_MS);
    expect(changes).toEqual([]);
  });

  it('says the carrier is gone when it leaves, and when the panorama stops', () => {
    watch(CHANNEL_HZ);
    play(steady(6));
    play(Array<ScopeFrame>(12).fill(withoutSignal!));
    expect(changes).toEqual([true, false]);
    play(steady(6));
    expect(changes).toEqual([true, false, true]);
    vi.advanceTimersByTime(CARRIER_LOST_MS);
    expect(changes).toEqual([true, false, true, false]);
  });

  it('does not count our own transmission', () => {
    watch(CHANNEL_HZ);
    transmitting = true;
    play(steady(10));
    expect(changes).toEqual([]);
  });

  it('needs lines fine enough to place a carrier, with the channel inside them', () => {
    const wide = { ...withSignal!, viewStartHz: CHANNEL_HZ - 169.5 * 2_105, viewEndHz: CHANNEL_HZ + 305.5 * 2_105 };
    const elsewhere = { ...withSignal!, viewStartHz: 14_000_000, viewEndHz: 14_200_000 };
    const audio = { ...withSignal!, source: 'audio_fft' as const };
    for (const frame of [wide, elsewhere, audio, { ...withSignal!, pixels: null }]) {
      watch(CHANNEL_HZ);
      play(Array<ScopeFrame>(40).fill(frame));
      expect(changes).toEqual([]);
    }
  });

  it('ignores the lines of the other panorama slot', () => {
    // Two panoramas with an overlapping span feed one sink. The other
    // slot's carrier alone confirms nothing on the watched panorama …
    watch(CHANNEL_HZ);
    play(steady(6), LINE_MS, 'radio:1');
    expect(changes).toEqual([]);
    // … and its carrier-free lines never dilute the watched window.
    watch(CHANNEL_HZ);
    for (const frame of steady(6)) {
      sink!(frame, 'radio:0');
      vi.advanceTimersByTime(LINE_MS);
      sink!(withoutSignal!, 'radio:1');
      vi.advanceTimersByTime(LINE_MS);
    }
    expect(changes).toEqual([true]);
  });

  it('drops the window when the panorama changes slot or session', () => {
    watch(CHANNEL_HZ);
    play(steady(6));
    expect(changes).toEqual([true]);
    // The panorama follows the other receiver now: the old window is gone,
    // and the first receiver's carrier no longer confirms anything.
    stream.selectedSlot = 'radio:1';
    sink!(withSignal!, 'radio:1');
    vi.advanceTimersByTime(LINE_MS);
    expect(changes).toEqual([true, false]);
    play(steady(6), LINE_MS, 'radio:0');
    expect(changes).toEqual([true, false]);
    // Back on the first receiver after a session restart: the window
    // restarts too — old lines never leak into the new session.
    stream.selectedSlot = 'radio:0';
    stream.sessionEpoch = 2;
    play(steady(6));
    expect(changes).toEqual([true, false, true]);
  });

  it('drops the window on the stream reset or staleness, with no new frame', () => {
    watch(CHANNEL_HZ);
    play(steady(6));
    expect(changes).toEqual([true]);
    // The panorama resets under the watch: the hint goes at once, without
    // waiting for the next frame (which may never come).
    publishGeometry(null);
    expect(changes).toEqual([true, false]);
    play(steady(6));
    expect(changes).toEqual([true, false, true]);
    // Its lines stop: the stream reports stale, and the hint goes at once.
    publishGeometry({ freshness: 'stale' });
    expect(changes).toEqual([true, false, true, false]);
  });

  it('drops the window when the stream keeps flowing but its lines turn unusable', () => {
    watch(CHANNEL_HZ);
    play(steady(6));
    expect(changes).toEqual([true]);
    // The span widens past what can place a carrier: every arriving line
    // re-arms the stream-silence timer, so only the unusable-lines count can
    // drop the hint — after CARRIER_LOST_MS without one usable line.
    const wide = { ...withSignal!, viewStartHz: CHANNEL_HZ - 169.5 * 2_105, viewEndHz: CHANNEL_HZ + 305.5 * 2_105 };
    play(Array<ScopeFrame>(8).fill(wide));
    expect(changes).toEqual([true]);
    play(Array<ScopeFrame>(12).fill(wide));
    expect(changes).toEqual([true, false]);
  });
});

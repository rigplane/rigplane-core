import { describe, it, expect, vi, beforeEach, afterEach, onTestFailed } from 'vitest';
import {
  RX_AF_LEVEL_MAX, RX_MAKEUP_GAIN_MAX, RxPlayer, WEBKITGTK_RENEWAL_INTERVAL_MS, afLevelToRxGain, softLimitCurve,
} from '../rx-player';
import { AUDIO_HEADER_SIZE, MSG_TYPE_RX, CODEC_OPUS, CODEC_PCM16, SAMPLE_RATE, FRAME_DURATION_MS } from '../constants';

let ctx: any;
beforeEach(() => {
  const gains: any[] = [];
  const panners: any[] = [];
  const splitters: any[] = [];
  const shapers: any[] = [];
  const srcs: any[] = [];
  ctx = {
    state: 'running', sampleRate: SAMPLE_RATE, currentTime: 0, destination: {},
    resume: vi.fn().mockResolvedValue(undefined), close: vi.fn().mockResolvedValue(undefined),
    createGain: vi.fn(() => {
      const g = { gain: { value: 1 }, connect: vi.fn() };
      gains.push(g);
      return g;
    }),
    createStereoPanner: vi.fn(() => {
      const p = { pan: { value: 0 }, connect: vi.fn() };
      panners.push(p);
      return p;
    }),
    createChannelSplitter: vi.fn((_n: number = 2) => {
      const s = { connect: vi.fn() };
      splitters.push(s);
      return s;
    }),
    createWaveShaper: vi.fn(() => {
      const w = { curve: null, oversample: 'none', connect: vi.fn() };
      shapers.push(w);
      return w;
    }),
    createBuffer: vi.fn((ch: number, n: number, sr: number) => {
      const planes = Array.from({ length: ch }, () => new Float32Array(n));
      return { duration: n / sr, length: n, numberOfChannels: ch,
        getChannelData: (channel: number) => planes[channel] };
    }),
    _lastSrc: null as any,
    _srcs: srcs,
    createBufferSource: vi.fn(function (this: any) {
      const src = {
        buffer: null, connect: vi.fn(), start: vi.fn(), stop: vi.fn(),
        addEventListener: vi.fn(), removeEventListener: vi.fn(),
      };
      srcs.push(src);
      ctx._lastSrc = src;
      return src;
    }),
    // Named accessors preserved for backward-compat with earlier tests.
    get _gain() { return gains[0]; },  // preGain
    _gains: gains,
    _panners: panners,
    _splitters: splitters,
    _shapers: shapers,
  };
  (globalThis as any).AudioContext = function () { return ctx; } as any;
});
afterEach(() => { delete (globalThis as any).AudioContext; });

function pcm16(n: number): ArrayBuffer {
  const buf = new ArrayBuffer(AUDIO_HEADER_SIZE + n * 2);
  const v = new DataView(buf);
  v.setUint8(0, MSG_TYPE_RX); v.setUint8(1, CODEC_PCM16);
  v.setUint16(4, SAMPLE_RATE / 100, true); v.setUint8(6, 1); v.setUint8(7, FRAME_DURATION_MS);
  return buf;
}

// Stub document.hidden (own property; delete restores the prototype getter).
// get()-based so a test can flip visibility mid-run, as MOR-3965 does.
function setHidden(hidden: boolean): void {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
}

describe('local RX playback diagnostics', () => {
  it('keeps candidate measurements disabled by default', () => {
    const p = new RxPlayer();
    const record = vi.spyOn(p as any, '_recordDecodedObservation');
    p.start(); p.feed(pcm16(480));
    expect(p.diagnosticSnapshot()).toBeNull();
    expect(record).not.toHaveBeenCalled();
    p.stop();
  });

  it('observes mono and stereo decoded planes without retaining samples', () => {
    const p = new RxPlayer(true); p.start();
    p.feed(pcm16(480));
    expect(p.diagnosticSnapshot()?.preRouting).toEqual({
      channelCount: 1, frameCount: 480, channels: [{ rms: 0, peak: 0 }],
    });
    const signal = new ArrayBuffer(AUDIO_HEADER_SIZE + 8);
    const v = new DataView(signal);
    v.setUint8(0, MSG_TYPE_RX); v.setUint8(1, CODEC_PCM16);
    v.setUint16(4, SAMPLE_RATE / 100, true); v.setUint8(6, 2);
    [16384, 0, -16384, 8192].forEach((n, i) => v.setInt16(AUDIO_HEADER_SIZE + i * 2, n, true));
    p.feed(signal);
    const snapshot = p.diagnosticSnapshot()!;
    expect(snapshot.preRouting?.channelCount).toBe(2);
    expect(snapshot.preRouting?.frameCount).toBe(2);
    expect(snapshot.preRouting?.channels[0]).toEqual({ rms: 0.5, peak: 0.5 });
    expect(snapshot.preRouting?.channels[1].rms).toBeCloseTo(Math.sqrt(0.25 ** 2 / 2));
    expect(snapshot.preRouting?.channels[1].peak).toBe(0.25);
    snapshot.preRouting!.channels[0].peak = 99;
    expect(p.diagnosticSnapshot()?.preRouting?.channels[0].peak).toBe(0.5);
    expect(Object.keys(p.stats().playback)).not.toContain('preRouting');
    p.stop();
    expect(p.diagnosticSnapshot()?.preRouting).toBeNull();
  });

  it('clears invalid or oversized decoded measurements and reports actual graph values', () => {
    const p = new RxPlayer(true);
    expect(p.diagnosticSnapshot()).toMatchObject({ preGain: null, sinkSelection: 'unavailable' });
    p.start(); p.feed(pcm16(480));
    const record = (data: Float32Array, channels = 1, length = data.length) =>
      (p as any)._recordDecoded({ length, numberOfChannels: channels, getChannelData: () => data });
    for (const data of [new Float32Array([NaN]), new Float32Array([Infinity])]) {
      record(data);
      expect(p.diagnosticSnapshot()?.preRouting).toBeNull();
    }
    record(new Float32Array([1]), 3);
    expect(p.diagnosticSnapshot()?.preRouting).toBeNull();
    record(new Float32Array([1]), 1, 5761);
    expect(p.diagnosticSnapshot()?.preRouting).toBeNull();
    const readOversized = vi.fn();
    (p as any)._recordDecodedObservation({ length: 5761, numberOfChannels: 1, getChannelData: readOversized });
    expect(readOversized).not.toHaveBeenCalled();
    p.volume = 0.4; p.setFocus('sub'); p.setSplitStereo(true);
    ctx._gains[0].gain.value = 0.2;
    expect(p.diagnosticSnapshot()).toMatchObject({
      volume: 0.4, preGain: 0.2, mainGain: 0, subGain: 1,
      focus: 'sub', splitStereo: true, sinkSelection: 'unsupported',
    });
    ctx.setSinkId = vi.fn(); ctx.sinkId = 'must-not-leak';
    ctx._gains[1].gain.value = NaN;
    expect(p.diagnosticSnapshot()).toMatchObject({ mainGain: null, sinkSelection: 'supported' });
    expect(JSON.stringify(p.diagnosticSnapshot())).not.toContain('must-not-leak');
    p.stop();
  });

  it('expires decoded aggregates after two seconds without new input', () => {
    const clock = vi.spyOn(performance, 'now').mockReturnValue(100);
    const p = new RxPlayer(true);
    try {
      p.start(); p.feed(pcm16(480));
      clock.mockReturnValue(2100);
      expect(p.diagnosticSnapshot()).toMatchObject({ decodedStatus: 'fresh', decodedAgeMs: 2000 });
      clock.mockReturnValue(2101);
      expect(p.diagnosticSnapshot()).toMatchObject({ decodedStatus: 'expired', decodedAgeMs: 2001, preRouting: null });
      p.feed(pcm16(480));
      expect(p.diagnosticSnapshot()).toMatchObject({ decodedStatus: 'fresh', decodedAgeMs: 0 });
    } finally {
      p.stop(); clock.mockRestore();
    }
  });

  it('keeps playback scheduling alive if candidate measurement fails', () => {
    const p = new RxPlayer(true);
    vi.spyOn(p as any, '_recordDecodedObservation').mockImplementation(() => { throw new Error('diagnostic failure'); });
    p.start();
    p.feed(pcm16(480));
    expect(p.stats().playback).toMatchObject({ decodedFrames: 1, scheduledFrames: 1 });
    expect(ctx._lastSrc.start).toHaveBeenCalledTimes(1);
    expect(p.diagnosticSnapshot()?.preRouting).toBeNull();
    p.stop();
  });

  it('distinguishes no input, malformed input, silent PCM, and nonzero PCM', () => {
    const p = new RxPlayer();
    expect(p.stats().playback).toMatchObject({ contextState: 'unavailable', pcmPeak: null });
    p.start();
    expect(p.stats().playback).toMatchObject({
      contextState: 'running', sampleRate: SAMPLE_RATE,
      receivedFrames: 0, validFrames: 0, decodedFrames: 0, scheduledFrames: 0, pcmPeak: null,
    });
    p.feed(new ArrayBuffer(2));
    expect(p.stats().playback).toMatchObject({ receivedFrames: 1, validFrames: 0 });
    p.feed(pcm16(480));
    expect(p.stats().playback).toMatchObject({
      receivedFrames: 2, validFrames: 1, decodedFrames: 1, scheduledFrames: 1, pcmPeak: 0,
    });
    const signal = pcm16(480);
    new DataView(signal).setInt16(AUDIO_HEADER_SIZE, 16384, true);
    p.feed(signal);
    expect(p.stats().playback).toMatchObject({ decodedFrames: 2, scheduledFrames: 2, pcmPeak: 50 });
    p.stop();
    expect(p.stats().playback).toMatchObject({ receivedFrames: 0, pcmPeak: null });
  });

  it('records actual suspended drops and only a safe resume error name, then clears success', async () => {
    ctx.state = 'suspended';
    ctx.resume.mockRejectedValue({ name: 'NotAllowedError', message: 'secret https://private' });
    const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
    await Promise.resolve(); await Promise.resolve();
    expect(p.stats().playback).toMatchObject({
      validFrames: 1, decodedFrames: 0, scheduledFrames: 0, suspendedDrops: 1,
      resumeOutcome: 'rejected', lastResumeError: 'NotAllowedError',
    });
    expect(JSON.stringify(p.stats())).not.toContain('secret');
    ctx.resume.mockResolvedValue(undefined);
    p.start();
    await Promise.resolve(); await Promise.resolve();
    expect(p.stats().playback).toMatchObject({ resumeOutcome: 'resolved', lastResumeError: null });
    p.stop();
  });

  it('ignores resume completion from a replaced context and bounds arbitrary error names', async () => {
    ctx.state = 'suspended';
    let reject!: (reason: unknown) => void;
    ctx.resume.mockReturnValue(new Promise((_, no) => { reject = no; }));
    const p = new RxPlayer(); p.start(); p.stop();
    ctx.resume.mockRejectedValue({ name: 'private-hostname-secret' });
    p.start();
    await Promise.resolve(); await Promise.resolve();
    expect(p.stats().playback.lastResumeError).toBe('UnknownError');
    reject({ name: 'NotAllowedError' });
    await Promise.resolve(); await Promise.resolve();
    expect(p.stats().playback.lastResumeError).toBe('UnknownError');
    p.stop();
  });
});

describe('RxPlayer', () => {
  it('creates AudioContext and routing graph on start', () => {
    const p = new RxPlayer(); p.start();
    // preGain + mainGain + subGain + limiter input scale (MOR-4210)
    expect(ctx.createGain).toHaveBeenCalledTimes(4);
    // The terminal node is the output limiter.
    const [shaper] = ctx._shapers;
    expect(shaper.connect).toHaveBeenCalledWith(ctx.destination);
    expect(p.active).toBe(true); p.stop();
  });
  it('is inactive before start and after stop', () => {
    const p = new RxPlayer();
    expect(p.active).toBe(false); p.start(); p.stop(); expect(p.active).toBe(false);
  });
  it('resumes suspended context', () => {
    ctx.state = 'suspended'; const p = new RxPlayer(); p.start(); p.start();
    expect(ctx.resume).toHaveBeenCalled(); p.stop();
  });
  it('handles missing AudioContext', () => {
    delete (globalThis as any).AudioContext;
    const p = new RxPlayer(); p.start(); expect(p.active).toBe(false);
  });
  it('clamps volume and applies to gain', () => {
    const p = new RxPlayer(); p.start();
    p.volume = -1; expect(p.volume).toBe(0);
    p.volume = 5; expect(p.volume).toBe(RX_AF_LEVEL_MAX);
    p.volume = 0.3; expect(ctx._gain.gain.value).toBeCloseTo(0.3); p.stop();
  });
  it('processes PCM16 frame and schedules playback', () => {
    const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
    expect(ctx.createBuffer).toHaveBeenCalledWith(1, 480, SAMPLE_RATE);
    expect(ctx.createBufferSource).toHaveBeenCalled();
    expect(ctx._lastSrc.start).toHaveBeenCalled();
    p.stop();
  });
  it('ignores feed when stopped', () => {
    new RxPlayer().feed(pcm16(480));
    expect(ctx.createBuffer).not.toHaveBeenCalled();
  });
  // MOR-1822: a packet with a valid RX header but an unsupported codec
  // reaches no playback branch, so `feed` refuses it — the manager must not
  // end the LIVE request's first-frame wait on it.
  it('refuses a valid header with an unsupported codec, accepts a playable frame', () => {
    const p = new RxPlayer(); p.start();
    const unknown = new ArrayBuffer(AUDIO_HEADER_SIZE + 2);
    const v = new DataView(unknown);
    v.setUint8(0, MSG_TYPE_RX); v.setUint8(1, 0x7f); // no codec by this id
    v.setUint16(4, SAMPLE_RATE / 100, true); v.setUint8(6, 1); v.setUint8(7, FRAME_DURATION_MS);
    expect(p.feed(unknown)).toBe(false);
    expect(ctx.createBuffer).not.toHaveBeenCalled();
    expect(p.feed(pcm16(480))).toBe(true);
    expect(ctx.createBuffer).toHaveBeenCalled();
    p.stop();
  });
  it('cleans up on stop', () => {
    const p = new RxPlayer(); p.start(); p.stop();
    expect(ctx.close).toHaveBeenCalled();
  });
});

describe('RxPlayer audio routing (#753)', () => {
  it('builds splitter + 2 gains + 2 panners graph on start', () => {
    const p = new RxPlayer();
    p.start();
    // 4 gains: preGain + mainGain + subGain + limiter input scale
    expect(ctx._gains.length).toBe(4);
    expect(ctx._panners.length).toBe(2);
    expect(ctx._splitters.length).toBe(1);
    p.stop();
  });

  it('default state: focus=both, split=off → both channels at unity after the centre pan, panners centred', () => {
    const p = new RxPlayer();
    p.start();
    const [_pre, mainG, subG] = ctx._gains;
    const [mainP, subP] = ctx._panners;
    // MOR-4210: the gain stage cancels the centre pan's -3 dB.
    expect(mainG.gain.value * centrePanEar).toBeCloseTo(1, 12);
    expect(subG.gain.value * centrePanEar).toBeCloseTo(1, 12);
    expect(mainP.pan.value).toBe(0);
    expect(subP.pan.value).toBe(0);
    p.stop();
  });

  it("setFocus('main') silences SUB gain", () => {
    const p = new RxPlayer();
    p.start();
    p.setFocus('main');
    const [_pre, mainG, subG] = ctx._gains;
    expect(mainG.gain.value * centrePanEar).toBeCloseTo(1, 12);
    expect(subG.gain.value).toBe(0);
    p.stop();
  });

  it("setFocus('sub') silences MAIN gain", () => {
    const p = new RxPlayer();
    p.start();
    p.setFocus('sub');
    const [_pre, mainG, subG] = ctx._gains;
    expect(mainG.gain.value).toBe(0);
    expect(subG.gain.value * centrePanEar).toBeCloseTo(1, 12);
    p.stop();
  });

  it("setFocus('both') restores both gains to their dB settings", () => {
    const p = new RxPlayer();
    p.start();
    p.setChannelGainDb('main', -6);
    p.setChannelGainDb('sub', -12);
    p.setFocus('main');
    p.setFocus('both');
    const [_pre, mainG, subG] = ctx._gains;
    expect(mainG.gain.value * centrePanEar).toBeCloseTo(0.5012, 3);  // -6 dB
    expect(subG.gain.value * centrePanEar).toBeCloseTo(0.2512, 3);   // -12 dB
    p.stop();
  });

  it('setSplitStereo(true) puts MAIN pan left, SUB pan right', () => {
    const p = new RxPlayer();
    p.start();
    p.setSplitStereo(true);
    const [mainP, subP] = ctx._panners;
    expect(mainP.pan.value).toBe(-1);
    expect(subP.pan.value).toBe(+1);
    p.stop();
  });

  it('setSplitStereo(false) centres both panners', () => {
    const p = new RxPlayer();
    p.start();
    p.setSplitStereo(true);
    p.setSplitStereo(false);
    const [mainP, subP] = ctx._panners;
    expect(mainP.pan.value).toBe(0);
    expect(subP.pan.value).toBe(0);
    p.stop();
  });

  it('setChannelGainDb clamps very negative dB to 0 linear', () => {
    const p = new RxPlayer();
    p.start();
    p.setChannelGainDb('main', -999);
    const [_pre, mainG] = ctx._gains;
    expect(mainG.gain.value).toBe(0);
    p.stop();
  });

  it('pre-start setFocus does not throw and persists to graph after start', () => {
    const p = new RxPlayer();
    p.setFocus('sub');
    p.setSplitStereo(true);
    p.start();
    const [_pre, mainG, subG] = ctx._gains;
    const [mainP, subP] = ctx._panners;
    expect(mainG.gain.value).toBe(0);
    expect(subG.gain.value).toBe(1);
    expect(mainP.pan.value).toBe(-1);
    expect(subP.pan.value).toBe(+1);
    p.stop();
  });

  it('volume still sets preGain (backwards-compat)', () => {
    const p = new RxPlayer();
    p.start();
    p.volume = 0.42;
    const [preGain] = ctx._gains;
    expect(preGain.gain.value).toBeCloseTo(0.42);
    p.stop();
  });

  it('split stereo keeps the hard-panned channels at their own gain (no centre compensation)', () => {
    const p = new RxPlayer();
    p.start();
    p.setSplitStereo(true);
    const [_pre, mainG, subG] = ctx._gains;
    // A hard pan already sends the mono channel to one ear at full level.
    expect(mainG.gain.value).toBe(1);
    expect(subG.gain.value).toBe(1);
    p.stop();
  });
});

/** Ear gain of a StereoPannerNode at pan 0 on mono input: the Web Audio
 *  spec's equal-power law, cos(pi/4) (about -3 dB). */
const centrePanEar = Math.cos(Math.PI / 4);

/** WaveShaperNode curve lookup per the Web Audio spec: linear interpolation
 *  over [-1, 1], inputs beyond the ends take the end values. */
function shape(curve: Float32Array, x: number): number {
  const n = curve.length;
  const v = ((n - 1) / 2) * (x + 1);
  if (v <= 0) return curve[0];
  if (v >= n - 1) return curve[n - 1];
  const k = Math.floor(v);
  const f = v - k;
  return (1 - f) * curve[k] + f * curve[k + 1];
}

/** One sample through the player's output stage as built: preGain → main
 *  gain → centre pan ear → limiter input scale → shaper curve. */
function outputSample(p: RxPlayer, x: number): number {
  const [pre, main, , limiterIn] = ctx._gains;
  const [shaper] = ctx._shapers;
  void p;
  return shape(shaper.curve, x * pre.gain.value * main.gain.value * centrePanEar * limiterIn.gain.value);
}

describe('RX makeup gain and output limiter (MOR-4210)', () => {
  it('maps AF level 100% to exact unity and 200% to +20 dB', () => {
    expect(afLevelToRxGain(0)).toBe(0);
    expect(afLevelToRxGain(0.5)).toBe(0.5);
    expect(afLevelToRxGain(1)).toBe(1);
    expect(20 * Math.log10(afLevelToRxGain(1.5))).toBeCloseTo(10, 9);
    expect(20 * Math.log10(afLevelToRxGain(2))).toBeCloseTo(20, 9);
    expect(afLevelToRxGain(2)).toBeCloseTo(RX_MAKEUP_GAIN_MAX, 12);
    expect(afLevelToRxGain(5)).toBeCloseTo(RX_MAKEUP_GAIN_MAX, 12);
    expect(afLevelToRxGain(-1)).toBe(0);
    expect(afLevelToRxGain(Number.NaN)).toBe(0);
  });

  it('applies the mapped gain to preGain and reports the AF level as volume', () => {
    const p = new RxPlayer();
    p.start();
    const [pre] = ctx._gains;
    p.volume = 1; expect(pre.gain.value).toBe(1);
    p.volume = 2; expect(pre.gain.value).toBeCloseTo(10, 12);
    expect(p.volume).toBe(2);
    p.stop();
  });

  it('starts a new graph at the stored makeup gain', () => {
    const p = new RxPlayer();
    p.volume = 2;
    p.start();
    expect(ctx._gains[0].gain.value).toBeCloseTo(10, 12);
    p.stop();
  });

  it('sends the destination only the limiter output', () => {
    const p = new RxPlayer();
    p.start();
    const [, , , limiterIn] = ctx._gains;
    const [mainP, subP] = ctx._panners;
    const [shaper] = ctx._shapers;
    expect(mainP.connect).toHaveBeenCalledWith(limiterIn);
    expect(subP.connect).toHaveBeenCalledWith(limiterIn);
    expect(limiterIn.connect).toHaveBeenCalledWith(shaper);
    expect(shaper.connect).toHaveBeenCalledWith(ctx.destination);
    const intoDestination = [...ctx._gains, ...ctx._panners, ...ctx._splitters, ...ctx._shapers]
      .filter(node => node.connect.mock.calls.some((call: unknown[]) => call[0] === ctx.destination));
    expect(intoDestination).toEqual([shaper]);
    expect(shaper.curve).toBeInstanceOf(Float32Array);
    p.stop();
  });

  it('keeps every output sample at or below 0 dBFS at +20 dB on a full-scale source', () => {
    const p = new RxPlayer();
    p.start();
    p.volume = 2;
    let peak = 0;
    for (let i = 0; i < 4800; i++) {
      const x = Math.sin((2 * Math.PI * 1000 * i) / SAMPLE_RATE);  // 0 dBFS sine
      peak = Math.max(peak, Math.abs(outputSample(p, x)));
    }
    expect(peak).toBeLessThanOrEqual(1);
    expect(peak).toBeGreaterThan(0.95);  // loud, not muted by the limiter
    p.stop();
  });

  it('keeps the IC-705 measured source (-7.8 dBFS peak) under 0 dBFS at every makeup step', () => {
    const p = new RxPlayer();
    p.start();
    const sourcePeak = Math.pow(10, -7.8 / 20);
    for (let level = 1; level <= RX_AF_LEVEL_MAX + 1e-9; level += 0.05) {
      p.volume = level;
      for (const x of [sourcePeak, -sourcePeak]) {
        expect(Math.abs(outputSample(p, x))).toBeLessThanOrEqual(1);
      }
    }
    p.stop();
  });

  it('passes quiet audio unchanged at AF 100% (no level jump for existing users)', () => {
    const p = new RxPlayer();
    p.start();
    p.volume = 1;
    for (const x of [0, 0.001, -0.01, 0.1, -0.3, 0.45]) {
      expect(outputSample(p, x)).toBeCloseTo(x, 5);
    }
    p.stop();
  });

  it('builds a monotonic, odd-symmetric curve that never exceeds full scale', () => {
    const curve = softLimitCurve();
    const mid = (curve.length - 1) / 2;
    expect(Number.isInteger(mid)).toBe(true);
    expect(curve[mid]).toBe(0);
    for (let k = 1; k < curve.length; k++) {
      expect(curve[k]).toBeGreaterThanOrEqual(curve[k - 1]);
      expect(Math.abs(curve[k])).toBeLessThan(1);
      expect(curve[curve.length - 1 - k]).toBeCloseTo(-curve[k], 7);
    }
  });
});

describe('RxPlayer jitter bounds (#1363)', () => {
  it('uses default 50/300 ms bounds without setJitterBounds', () => {
    const p = new RxPlayer();
    p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(480));
    // Floor 50 ms → nextPlayTime resets to 0 + 0.05 = 0.05.
    expect(ctx._lastSrc.start).toHaveBeenCalledTimes(1);
    expect(ctx._lastSrc.start.mock.calls[0][0]).toBeCloseTo(0.05, 5);
    p.stop();
  });

  it('setJitterBounds(100, 500) changes floor used by reset', () => {
    const p = new RxPlayer();
    p.start();
    p.setJitterBounds(100, 500);
    ctx.currentTime = 0;
    p.feed(pcm16(480));
    // Floor 100 ms → nextPlayTime resets to 0 + 0.10 = 0.10.
    expect(ctx._lastSrc.start).toHaveBeenCalledTimes(1);
    expect(ctx._lastSrc.start.mock.calls[0][0]).toBeCloseTo(0.10, 5);
    p.stop();
  });

  it('increasing the jitter floor preserves already queued audio', () => {
    const p = new RxPlayer();
    p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(480));
    p.setJitterBounds(200, 1000);
    p.feed(pcm16(480));
    expect(ctx._lastSrc.start.mock.calls[0][0]).toBeCloseTo(0.06, 5);
    expect(p.stats().underruns).toBe(0);
    p.stop();
  });
});

describe('RxPlayer suspended-context recovery (MOR-239)', () => {
  it('start() resumes a context that is created suspended (WKWebView autoplay)', () => {
    ctx.state = 'suspended';
    const p = new RxPlayer();
    p.start();
    expect(ctx.resume).toHaveBeenCalled();
    p.stop();
  });

  it('drops the frame while suspended but re-attempts resume and warns (not silent)', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    ctx.state = 'suspended';
    const p = new RxPlayer();
    p.start();
    ctx.resume.mockClear();

    p.feed(pcm16(480));

    // Frame can't play on a suspended ctx, but instead of a silent return
    // we re-attempt resume() and surface a warning so it's observable.
    expect(ctx.createBufferSource).not.toHaveBeenCalled();
    expect(ctx.resume).toHaveBeenCalled();
    expect(warn).toHaveBeenCalled();
    p.stop();
    warn.mockRestore();
  });

  it('plays frames once the context has resumed to running', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    ctx.state = 'suspended';
    const p = new RxPlayer();
    p.start();
    p.feed(pcm16(480));           // dropped — suspended
    expect(ctx._lastSrc).toBeNull();

    ctx.state = 'running';        // resume() honoured by the gesture
    p.feed(pcm16(480));           // now audible
    expect(ctx.createBufferSource).toHaveBeenCalled();
    expect(ctx._lastSrc.start).toHaveBeenCalled();
    p.stop();
    warn.mockRestore();
  });

  it('re-attempts resume on focus/visibility regain (WKWebView re-suspend)', () => {
    ctx.state = 'suspended';
    const p = new RxPlayer();
    p.start();
    ctx.resume.mockClear();
    window.dispatchEvent(new Event('focus'));
    expect(ctx.resume).toHaveBeenCalled();
    p.stop();
    // After stop the listener must be gone — no further resume calls.
    ctx.resume.mockClear();
    window.dispatchEvent(new Event('focus'));
    expect(ctx.resume).not.toHaveBeenCalled();
  });

  it('re-attempts resume on pointerup and touchend gestures (MOR-6872)', () => {
    ctx.state = 'suspended';
    const p = new RxPlayer();
    p.start();
    ctx.resume.mockClear();
    window.dispatchEvent(new Event('pointerup'));
    expect(ctx.resume).toHaveBeenCalledTimes(1);
    ctx.resume.mockClear();
    window.dispatchEvent(new Event('touchend'));
    expect(ctx.resume).toHaveBeenCalledTimes(1);
    p.stop();
    // After stop the gesture listeners must be gone — no further resume calls.
    ctx.resume.mockClear();
    window.dispatchEvent(new Event('pointerup'));
    window.dispatchEvent(new Event('touchend'));
    expect(ctx.resume).not.toHaveBeenCalled();
  });
});

describe('RxPlayer non-running context observability (MOR-4740)', () => {
  // WebKit moves the playback context to 'interrupted' when the session's
  // first capture opens the audio session. That state used to fall through
  // _ensureRunning with no counter and no warn. This PR is instrumentation
  // only: counting and warning cover EVERY non-running state, but playback
  // behaviour is unchanged — resume() is still attempted for 'suspended'
  // only, exactly as on main.
  it('counts and warns naming the state while interrupted, without attempting resume (WebKit)', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    ctx.state = 'interrupted';
    const p = new RxPlayer();
    p.start();
    ctx.resume.mockClear();

    p.feed(pcm16(480));
    p.feed(pcm16(480));

    expect(ctx.createBufferSource).not.toHaveBeenCalled();
    // Instrumentation only: no resume attempt for a non-'suspended' state.
    expect(ctx.resume).not.toHaveBeenCalled();
    expect(warn.mock.calls.some(([message]) => String(message).includes('interrupted'))).toBe(true);
    expect(p.stats().droppedFrames).toBe(2);
    expect(p.stats().playback).toMatchObject({
      contextState: 'interrupted', receivedFrames: 2, scheduledFrames: 0, suspendedDrops: 2,
    });
    p.stop();
    warn.mockRestore();
  });

  it('keeps the per-drop warnings bounded while a non-running state persists', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    ctx.state = 'interrupted';
    const p = new RxPlayer();
    p.start();
    ctx.resume.mockClear();

    for (let i = 0; i < 400; i++) p.feed(pcm16(480));
    expect(ctx.createBufferSource).not.toHaveBeenCalled();
    expect(ctx.resume).not.toHaveBeenCalled();
    expect(p.stats().playback).toMatchObject({
      contextState: 'interrupted', receivedFrames: 400, scheduledFrames: 0, suspendedDrops: 400,
    });
    expect(warn).toHaveBeenCalledTimes(5);   // drops 1, 2, 3, 200 and 400
    p.stop();
    warn.mockRestore();
  });

  it('plays frames once an interrupted context returns to running — same context, no restart', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    ctx.state = 'interrupted';
    const p = new RxPlayer();
    p.start();
    p.feed(pcm16(480));           // dropped — interrupted
    expect(ctx._lastSrc).toBeNull();

    ctx.state = 'running';        // the audio-session interruption ended
    ctx.currentTime = 0;
    p.feed(pcm16(480));           // schedules again on the same context
    expect(ctx.createBufferSource).toHaveBeenCalled();
    expect(ctx._lastSrc.start).toHaveBeenCalled();
    expect(ctx.close).not.toHaveBeenCalled();
    p.stop();
    warn.mockRestore();
  });

  it('counts and warns on a closed context, without attempting resume', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const p = new RxPlayer();
    p.start();
    ctx.resume.mockClear();
    ctx.state = 'closed';
    p.feed(pcm16(480));
    p.feed(pcm16(480));
    expect(ctx.resume).not.toHaveBeenCalled();
    expect(warn.mock.calls.some(([message]) => String(message).includes('closed'))).toBe(true);
    expect(p.stats().playback).toMatchObject({
      contextState: 'closed', receivedFrames: 2, scheduledFrames: 0, suspendedDrops: 2,
    });
    p.stop();
    warn.mockRestore();
  });
});

describe('RxPlayer link-quality stats (MOR-585)', () => {
  it('starts with zeroed stats', () => {
    const p = new RxPlayer();
    p.start();
    expect(p.stats()).toMatchObject({ underruns: 0, bufferDepthMs: 0, droppedFrames: 0 });
    p.stop();
  });

  it('does NOT count the initial priming rebase as an underrun', () => {
    const p = new RxPlayer();
    p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(480));           // first frame: nextPlayTime 0 → floor rebase
    expect(p.stats().underruns).toBe(0);
    p.stop();
  });

  it('keeps queued 20 ms audio contiguous after a delayed feed', () => {
    const p = new RxPlayer();
    p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(960)); // scheduled from 50 to 70 ms
    const previousEnd = ctx._lastSrc.start.mock.calls[0][0] + 0.020;
    ctx.currentTime = 0.050; // 20 ms remain; playback has not drained
    p.feed(pcm16(960));
    expect(ctx._lastSrc.start.mock.calls[0][0]).toBeCloseTo(previousEnd, 8);
    expect(p.stats().underruns).toBe(0);
    p.stop();
  });

  it('counts a real underrun when playback catches up with the schedule', () => {
    const p = new RxPlayer();
    p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(480));           // primes: nextPlayTime ≈ 0.06
    ctx.currentTime = 10;         // playback ran past the buffer — it drained
    p.feed(pcm16(480));           // late frame → rebase = underrun
    expect(p.stats().underruns).toBe(1);
    p.stop();
  });

  it('flush() rebase after reconnect is not an underrun', () => {
    const p = new RxPlayer();
    p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(480));
    p.flush();                    // reconnect path resets the schedule
    ctx.currentTime = 10;
    p.feed(pcm16(480));
    expect(p.stats().underruns).toBe(0);
    p.stop();
  });

  it('reports current jitter-buffer depth in ms', () => {
    const p = new RxPlayer();
    p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(480));           // floor 50 ms + 10 ms frame → 60 ms ahead
    expect(p.stats().bufferDepthMs).toBe(60);
    p.stop();
  });

  it('buffer depth is 0 when idle or stopped', () => {
    const p = new RxPlayer();
    expect(p.stats().bufferDepthMs).toBe(0);
    p.start();
    expect(p.stats().bufferDepthMs).toBe(0);
    p.stop();
    expect(p.stats().bufferDepthMs).toBe(0);
  });

  it('counts frames dropped at the jitter ceiling', () => {
    const p = new RxPlayer();
    p.start();
    p.setJitterBounds(50, 65);    // ceiling between frame boundaries (no FP ties)
    ctx.currentTime = 0;
    p.feed(pcm16(480));           // → 0.06
    p.feed(pcm16(480));           // 0.06 < 0.065 → scheduled → 0.07
    p.feed(pcm16(480));           // 0.07 > 0.065 → dropped
    expect(p.stats().droppedFrames).toBe(1);
    expect(p.stats().playback).toMatchObject({ decodedFrames: 3, scheduledFrames: 2, suspendedDrops: 0 });
    p.stop();
  });

  it('counts frames dropped while the context is suspended', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    ctx.state = 'suspended';
    const p = new RxPlayer();
    p.start();
    p.feed(pcm16(480));
    expect(p.stats().droppedFrames).toBe(1);
    p.stop();
    warn.mockRestore();
  });

  it('stop() resets all counters', () => {
    const p = new RxPlayer();
    p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(480));
    ctx.currentTime = 10;
    p.feed(pcm16(480));           // 1 underrun
    p.stop();
    expect(p.stats()).toMatchObject({ underruns: 0, bufferDepthMs: 0, droppedFrames: 0 });
  });
});

describe('RxPlayer hidden-tab burst absorption (MOR-3965)', () => {
  afterEach(() => { delete (document as any).hidden; });

  it('absorbs a 2 s burst while hidden, then keeps absorbing later bursts', () => {
    setHidden(true);
    const p = new RxPlayer(); p.start();
    ctx.currentTime = 0;
    // A throttled background tab delivers WS frames in one burst at a
    // single currentTime — 100 x 20 ms frames = 2 s of audio at once.
    for (let i = 0; i < 100; i++) p.feed(pcm16(960));
    expect(p.stats().playback.scheduledFrames).toBe(100);
    expect(p.stats().droppedFrames).toBe(0);
    expect(p.stats().underruns).toBe(0);
    const starts = ctx._srcs.map((s: any) => s.start.mock.calls[0][0]);
    expect(starts[0]).toBeCloseTo(0.4, 5);   // primed at the 400 ms background floor
    for (let i = 1; i < starts.length; i++) {
      expect(starts[i] - starts[i - 1]).toBeCloseTo(0.02, 6);  // contiguous, no re-prime
    }
    // The clock moved on; the next burst continues the same timeline.
    ctx.currentTime = 2.0;
    for (let i = 0; i < 20; i++) p.feed(pcm16(960));
    expect(p.stats().playback.scheduledFrames).toBe(120);
    expect(p.stats().droppedFrames).toBe(0);
    expect(p.stats().underruns).toBe(0);
    expect(ctx._srcs[100].start.mock.calls[0][0]).toBeCloseTo(2.4, 5);
    p.stop();
  });

  it('drops the same burst at the foreground ceiling while visible (foreground unchanged)', () => {
    setHidden(false);
    const p = new RxPlayer(); p.start();
    ctx.currentTime = 0;
    for (let i = 0; i < 100; i++) p.feed(pcm16(960));
    // Foreground bounds: starts 0.05..0.29 (13 frames fit under 300 ms), 87 dropped.
    expect(p.stats().playback.scheduledFrames).toBe(13);
    expect(p.stats().droppedFrames).toBe(87);
    p.stop();
  });

  it('trims the hidden backlog to the foreground ceiling when the page becomes visible', () => {
    setHidden(true);
    const p = new RxPlayer(); p.start();
    ctx.currentTime = 0;
    for (let i = 0; i < 100; i++) p.feed(pcm16(960));  // sources at 0.4 .. 2.38 s
    setHidden(false);
    ctx.currentTime = 1.003;   // odd clock value — no FP tie with the 20 ms grid
    document.dispatchEvent(new Event('visibilitychange'));
    const starts = ctx._srcs.map((s: any) => s.start.mock.calls[0][0]);
    const now = 1.003, limit = now + 0.3;
    for (let i = 0; i < starts.length; i++) {
      if (starts[i] > limit) expect(ctx._srcs[i].stop).toHaveBeenCalledTimes(1);
      if (starts[i] <= now) expect(ctx._srcs[i].stop).not.toHaveBeenCalled();
    }
    // 55 whole not-yet-started buffers beyond the limit were dropped in one trim.
    expect(p.stats().droppedFrames).toBe(55);
    // Schedule head is back within the foreground bounds (297 ms ≤ 300 ms)…
    expect(p.stats().bufferDepthMs).toBe(297);
    // …and the next frame continues right after the kept tail, with no gap
    // and no spurious underrun.
    p.feed(pcm16(960));
    expect(ctx._srcs[100].start.mock.calls[0][0]).toBeCloseTo(1.3, 5);
    expect(ctx._srcs[100].stop).not.toHaveBeenCalled();
    expect(p.stats().underruns).toBe(0);
    p.stop();
  });

  it('flush() stops pending sources without counting drops (MOR-3965 reconnect)', () => {
    setHidden(true);
    const p = new RxPlayer(); p.start();
    ctx.currentTime = 0;
    for (let i = 0; i < 10; i++) p.feed(pcm16(960));
    p.flush();
    for (const s of ctx._srcs) expect(s.stop).toHaveBeenCalledTimes(1);
    expect(p.stats().droppedFrames).toBe(0);
    ctx.currentTime = 5; p.feed(pcm16(960));
    expect(ctx._srcs.at(-1).start.mock.calls[0][0]).toBeCloseTo(5.4, 5);
    expect(p.stats().underruns).toBe(0);
    p.stop();
  });

  it('respects configured bounds wider than the background constants while hidden', () => {
    setHidden(true);
    const p = new RxPlayer(); p.start();
    p.setJitterBounds(1000, 8000);
    ctx.currentTime = 0;
    p.feed(pcm16(960));
    expect(ctx._lastSrc.start.mock.calls[0][0]).toBeCloseTo(1.0, 5);  // configured floor wins
    for (let i = 0; i < 249; i++) p.feed(pcm16(960));   // ~5 s backlog: beyond 4 s, within 8 s
    expect(p.stats().droppedFrames).toBe(0);
    expect(p.stats().playback.scheduledFrames).toBe(250);
    p.stop();
  });

  it('detaches the visibilitychange listener on stop()', () => {
    const add = vi.spyOn(document, 'addEventListener');
    const remove = vi.spyOn(document, 'removeEventListener');
    try {
      const p = new RxPlayer(); p.start();
      const added = add.mock.calls.filter(([event]) => event === 'visibilitychange');
      expect(added.length).toBe(1);
      p.stop();
      expect(remove).toHaveBeenCalledWith('visibilitychange', added[0][1]);
    } finally {
      add.mockRestore(); remove.mockRestore();
    }
  });
});

describe('RxPlayer delivery stalls while the window is not focused (MOR-4221)', () => {
  // The audio clock keeps running while the page's main thread is starved
  // (App Nap, an unfocused WKWebView); the WS frames then arrive late and all
  // at once. FRAME is the 20 ms frame period the server sends at.
  const FRAME = 0.02;
  let tick: number;
  const at = (frames: number) => frames * FRAME;
  function steady(p: RxPlayer, frames: number): void {
    for (let i = 0; i < frames; i++) { tick++; ctx.currentTime = at(tick); p.feed(pcm16(960)); }
  }
  /** The main thread stalls for `seconds`, then delivers every frame that
   *  piled up during the stall in one burst. */
  function stall(p: RxPlayer, seconds: number): void {
    const burst = Math.round(seconds / FRAME);
    tick += burst;
    ctx.currentTime = at(tick);
    for (let i = 0; i < burst; i++) p.feed(pcm16(960));
  }
  beforeEach(() => { tick = 0; setHidden(false); });
  afterEach(() => { delete (document as any).hidden; });

  it('keeps every late burst and runs dry only on the first stall (visible window, 1 s stalls)', () => {
    const p = new RxPlayer(); p.start();
    steady(p, 100);
    stall(p, 1.0);
    // The first stall is unavoidable: nothing is known about stalls yet.
    expect(p.stats().underruns).toBe(1);
    steady(p, 100);
    stall(p, 1.0);
    steady(p, 100);
    stall(p, 1.0);
    // The kept burst deepened the buffer by the stall, so the next two stalls
    // find audio still queued: no new underrun, and no frame dropped at the
    // old 300 ms ceiling.
    expect(p.stats().underruns).toBe(1);
    expect(p.stats().droppedFrames).toBe(0);
    expect(p.stats().playback.scheduledFrames).toBe(100 * 3 + 50 * 3);
    // After the first stall the timeline is contiguous: no gap, no re-prime.
    const starts = ctx._srcs.map((src: any) => src.start.mock.calls[0][0]);
    for (let i = 102; i < starts.length; i++) {
      expect(starts[i] - starts[i - 1]).toBeCloseTo(FRAME, 6);
    }
    p.stop();
  });

  it('leaves the foreground bounds alone below the stall threshold', () => {
    const p = new RxPlayer(); p.start();
    steady(p, 50);
    tick += 10; ctx.currentTime = at(tick);   // a 200 ms hiccup: ordinary jitter
    for (let i = 0; i < 100; i++) p.feed(pcm16(960));
    expect(p.stats().playback.scheduledFrames).toBe(50 + 13);
    expect(p.stats().droppedFrames).toBe(87);
    p.stop();
  });

  it('forgets the stalls on flush() (reconnect)', () => {
    const p = new RxPlayer(); p.start();
    steady(p, 50);
    stall(p, 1.0);
    p.flush();
    ctx.currentTime += 5;
    for (let i = 0; i < 100; i++) p.feed(pcm16(960));
    expect(p.stats().playback.scheduledFrames).toBe(50 + 50 + 13);
    expect(p.stats().droppedFrames).toBe(87);
    p.stop();
  });

  it('does not take a paused stream that restarts (audio_start) for a stall', () => {
    const p = new RxPlayer(); p.start();
    steady(p, 50);
    ctx.currentTime += 10;        // the server stopped the stream for 10 s
    p.start();                    // audio_start re-invokes start() on the running context
    for (let i = 0; i < 100; i++) p.feed(pcm16(960));
    expect(p.stats().playback.scheduledFrames).toBe(50 + 13);
    p.stop();
  });

  it('does not re-record an ended stall from a burst delivered after the window is back', () => {
    const p = new RxPlayer(); p.start();
    steady(p, 100);
    tick += 50; ctx.currentTime = at(tick);   // 1 s stall; the buffer ran dry
    window.dispatchEvent(new Event('focus'));  // focus returns before the burst lands
    for (let i = 0; i < 50; i++) p.feed(pcm16(960));
    // Foreground bounds again: the burst is cut at the 300 ms ceiling, the
    // latency is not held at ~1 s.
    expect(p.stats().bufferDepthMs).toBeLessThanOrEqual(310);   // 50 ms floor + 13 frames
    expect(p.stats().playback.scheduledFrames).toBe(100 + 13);
    p.stop();
  });

  it('returns to the configured latency when the window is back in the foreground', () => {
    const p = new RxPlayer(); p.start();
    steady(p, 100);
    stall(p, 1.0);
    expect(p.stats().bufferDepthMs).toBeGreaterThan(1000);
    window.dispatchEvent(new Event('focus'));
    expect(p.stats().bufferDepthMs).toBeLessThanOrEqual(300);
    // And the next burst is bounded by the configured ceiling again.
    const before = p.stats().playback.scheduledFrames;
    for (let i = 0; i < 100; i++) p.feed(pcm16(960));
    expect(p.stats().playback.scheduledFrames - before).toBeLessThan(10);
    p.stop();
  });
});

describe('RxPlayer mid-stream codec switch (MOR-588)', () => {
  // Adaptive egress (server-side controller) switches PCM16↔Opus
  // mid-stream; the codec byte travels per frame. The player must
  // re-init the WebCodecs Opus decoder on every switch (the server
  // starts a fresh encoder stream) without rebasing the schedule.
  class FakeAudioDecoder {
    static instances: FakeAudioDecoder[] = [];
    state = 'unconfigured';
    config: any = null;
    chunks: any[] = [];
    constructor(public init: any) { FakeAudioDecoder.instances.push(this); }
    configure(cfg: any) { this.config = cfg; this.state = 'configured'; }
    decode(chunk: any) {
      this.chunks.push(chunk);
      // Synchronously emit one decoded 480-frame mono buffer.
      this.init.output({
        numberOfFrames: 480, numberOfChannels: 1, sampleRate: SAMPLE_RATE,
        copyTo: vi.fn(), close: vi.fn(),
      });
    }
    close() { this.state = 'closed'; }
  }
  class FakeEncodedAudioChunk {
    constructor(public init: any) {}
  }

  function opus(): ArrayBuffer {
    const buf = new ArrayBuffer(AUDIO_HEADER_SIZE + 40);
    const v = new DataView(buf);
    v.setUint8(0, MSG_TYPE_RX); v.setUint8(1, CODEC_OPUS);
    v.setUint16(4, SAMPLE_RATE / 100, true); v.setUint8(6, 1); v.setUint8(7, FRAME_DURATION_MS);
    return buf;
  }

  beforeEach(() => {
    FakeAudioDecoder.instances = [];
    vi.stubGlobal('AudioDecoder', FakeAudioDecoder);
    vi.stubGlobal('EncodedAudioChunk', FakeEncodedAudioChunk);
  });
  afterEach(() => { vi.unstubAllGlobals(); });

  it('PCM16→Opus switch initialises a fresh Opus decoder', () => {
    const p = new RxPlayer(); p.start();
    p.feed(pcm16(480));
    expect(FakeAudioDecoder.instances.length).toBe(0);
    p.feed(opus());
    expect(FakeAudioDecoder.instances.length).toBe(1);
    expect(p.stats().playback).toMatchObject({ validFrames: 2, decodedFrames: 2, scheduledFrames: 2 });
    expect(FakeAudioDecoder.instances[0].config?.codec).toBe('opus');
    p.stop();
  });

  it('flush() discards Opus output still pending in the old decoder (MOR-3965 reconnect)', () => {
    const p = new RxPlayer(); p.start();
    // A delayed (background) decoder: output arrives only when released.
    const pending: Array<() => void> = [];
    const decode = vi.spyOn(FakeAudioDecoder.prototype, 'decode').mockImplementation(function (this: any) {
      const init = this.init;
      pending.push(() => init.output({
        numberOfFrames: 480, numberOfChannels: 1, sampleRate: SAMPLE_RATE,
        copyTo: vi.fn(), close: vi.fn(),
      }));
    });
    p.feed(opus());
    const old = FakeAudioDecoder.instances[0];
    p.flush();                       // reconnect before the decode finished
    expect(old.state).toBe('closed');
    pending.forEach(release => release());   // the old output lands late
    expect(ctx.createBufferSource).not.toHaveBeenCalled();
    decode.mockRestore();
    p.feed(opus());                  // fresh frames use a fresh decoder
    expect(FakeAudioDecoder.instances.length).toBe(2);
    expect(FakeAudioDecoder.instances[1].state).toBe('configured');
    expect(ctx.createBufferSource).toHaveBeenCalledTimes(1);
    p.stop();
  });

  it('Opus→PCM16 switch closes the stale Opus decoder and keeps playing', () => {
    const p = new RxPlayer(); p.start();
    p.feed(opus());
    const dec = FakeAudioDecoder.instances[0];
    expect(dec.state).toBe('configured');
    p.feed(pcm16(480));
    expect(dec.state).toBe('closed');
    // PCM frame still scheduled — switch is seamless.
    expect(ctx._lastSrc.start).toHaveBeenCalled();
    p.stop();
  });

  it('Opus→PCM16→Opus re-init builds a NEW decoder for the fresh server stream', () => {
    const p = new RxPlayer(); p.start();
    p.feed(opus());
    p.feed(pcm16(480));
    p.feed(opus());
    expect(FakeAudioDecoder.instances.length).toBe(2);
    expect(FakeAudioDecoder.instances[0].state).toBe('closed');
    expect(FakeAudioDecoder.instances[1].state).toBe('configured');
    // The fresh decoder's timestamps restart at 0 (fresh encoder stream).
    expect(FakeAudioDecoder.instances[1].chunks[0].init.timestamp).toBe(0);
    p.stop();
  });

  it('does not rebase the playback schedule on a switch (no audible gap)', () => {
    const p = new RxPlayer(); p.start();
    ctx.currentTime = 0;
    p.feed(pcm16(480));   // primes: floor 0.05 + 10 ms → nextPlayTime 0.06
    p.feed(opus());        // decoded buffer must continue at 0.06, not re-floor
    const calls = ctx._lastSrc.start.mock.calls;
    expect(calls[0][0]).toBeCloseTo(0.06, 5);
    expect(p.stats().underruns).toBe(0);
    p.stop();
  });

  it('stop() resets codec tracking — restart does not misread a switch', () => {
    const p = new RxPlayer(); p.start();
    p.feed(opus());
    p.stop();
    p.start();
    p.feed(opus());
    expect(FakeAudioDecoder.instances.length).toBe(2);
    expect(FakeAudioDecoder.instances[1].state).toBe('configured');
    p.stop();
  });
});

describe('RxPlayer mono routing (MOR-239)', () => {
  it('routes a mono (1-ch) PCM16 buffer to the audible MAIN channel', () => {
    const p = new RxPlayer();
    p.start();                    // default focus='both' → MAIN gain audible
    p.feed(pcm16(480));           // header marks 1 channel

    // Mono buffer allocated as 1 channel...
    expect(ctx.createBuffer).toHaveBeenCalledWith(1, 480, SAMPLE_RATE);
    // ...fed into preGain (→ splitter[0] → mainGain → mainPanner → destination).
    const [preGain, mainGain] = ctx._gains;
    expect(ctx._lastSrc.connect).toHaveBeenCalledWith(preGain);
    // MAIN channel must carry audible gain so mono lands on an output, not
    // only on the silenced SUB (channel 1) of the splitter.
    expect(mainGain.gain.value).toBeGreaterThan(0);
    p.stop();
  });
});

// WebKitGTK AudioContext renewal (MOR-6243): one suspend()+resume() soon
// after playback starts, then every 300 s; only on WebKitGTK, only while
// playing, never after stop(). The engine is stubbed via navigator.userAgent
// (own property; delete restores the prototype getter).
describe('RxPlayer WebKitGTK context renewal (MOR-6243)', () => {
  const WEBKITGTK_UA =
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.4 Safari/605.1.15';
  const MACOS_WKWEBVIEW_UA =
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)';
  const CHROME_UA =
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36';

  function stubUserAgent(ua: string): void {
    Object.defineProperty(navigator, 'userAgent', { configurable: true, get: () => ua });
  }

  beforeEach(() => {
    // Fake only the timers the renewal uses. With everything faked, an
    // animation-frame loop left running by an earlier file in this worker moves
    // into this clock and runs hundreds of frames inside each long advance,
    // which times the test out on a loaded runner (MOR-6983).
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    ctx.suspend = vi.fn().mockImplementation(() => {
      ctx.state = 'suspended';
      return Promise.resolve();
    });
    ctx.resume = vi.fn().mockImplementation(() => {
      ctx.state = 'running';
      return Promise.resolve();
    });
  });
  afterEach(() => {
    vi.useRealTimers();
    delete (navigator as any).userAgent;
  });

  it('renews soon after playback starts and then every 300 s', async () => {
    // Failure-only diagnostics (MOR-6983): the file runs under fake timers
    // (which also fake the clock), so read the real clock explicitly and
    // record the wall time each step took. Printed only when this test
    // fails or times out, to tell a slow CI host apart from timers that
    // never fired.
    const wallStart = vi.getRealSystemTime();
    const steps: string[] = [];
    const mark = (label: string): void => {
      steps.push(`${label}=${vi.getRealSystemTime() - wallStart}ms`);
    };
    onTestFailed(() => {
      console.log(
        `[rx-player renewal] wall elapsed per step: ${steps.join(' ')}; `
        + `suspend=${ctx.suspend.mock.calls.length} `
        + `resume=${ctx.resume.mock.calls.length}`,
      );
    });
    stubUserAgent(WEBKITGTK_UA);
    const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
    mark('start');
    await vi.advanceTimersByTimeAsync(2_999);
    mark('after-2999');
    expect(ctx.suspend).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    mark('after-3000');
    expect(ctx.suspend).toHaveBeenCalledTimes(1);
    expect(ctx.resume).toHaveBeenCalledTimes(1);
    expect(p.stats().playback.resumeOutcome).toBe('resolved');
    await vi.advanceTimersByTimeAsync(WEBKITGTK_RENEWAL_INTERVAL_MS - 1);
    mark('after-interval-minus-1');
    expect(ctx.suspend).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    mark('after-interval');
    expect(ctx.suspend).toHaveBeenCalledTimes(2);
    expect(ctx.resume).toHaveBeenCalledTimes(2);
    p.stop();
  });

  it('reports a rejected renewal resume through the existing resume diagnostics', async () => {
    stubUserAgent(WEBKITGTK_UA);
    ctx.resume = vi.fn().mockRejectedValue(Object.assign(new Error('denied'), { name: 'NotAllowedError' }));
    const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
    await vi.advanceTimersByTimeAsync(3_000);
    expect(ctx.suspend).toHaveBeenCalledTimes(1);
    expect(p.stats().playback).toMatchObject({
      contextState: 'suspended', resumeOutcome: 'rejected', lastResumeError: 'NotAllowedError',
    });
    p.stop();
  });

  it('does not renew on a non-WebKitGTK engine', async () => {
    stubUserAgent(MACOS_WKWEBVIEW_UA);
    const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
    await vi.advanceTimersByTimeAsync(400_000);
    expect(ctx.suspend).not.toHaveBeenCalled();
    p.stop();
  });

  it('does not renew after stop()', async () => {
    stubUserAgent(WEBKITGTK_UA);
    const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
    p.stop();
    await vi.advanceTimersByTimeAsync(400_000);
    expect(ctx.suspend).not.toHaveBeenCalled();
  });

  it('does not renew when nothing is playing', async () => {
    stubUserAgent(WEBKITGTK_UA);
    const p = new RxPlayer(); p.start();
    await vi.advanceTimersByTimeAsync(400_000);
    expect(ctx.suspend).not.toHaveBeenCalled();
    p.stop();
  });

  // Point: the delay must not accumulate. While the context is suspended
  // its clock stands still, but decoded chunks keep landing on the frozen
  // timeline (the WebCodecs output callback schedules without a state
  // check), so every renewal would add its gap to the scheduled queue.
  // The renewal therefore runs the backlog trim (the hidden-window path)
  // afterwards and pulls the queue back to the priming floor.
  it('brings the scheduled queue back to its target after a renewal; 10 renewals do not add up', async () => {
    stubUserAgent(WEBKITGTK_UA);
    const FLOOR_MS = 50;   // default jitter floor (setJitterBounds untouched)
    // Suspend holds the renewal in its gap until the test releases it; the
    // audio clock stands still while suspended.
    const gapResolvers: Array<() => void> = [];
    ctx.suspend = vi.fn().mockImplementation(() => {
      ctx.state = 'suspended';
      return new Promise<void>((resolve) => { gapResolvers.push(resolve); });
    });
    const p = new RxPlayer(); p.start();
    ctx.currentTime = 0;
    // Steady state: feed 6 x 10 ms chunks with the clock advancing normally.
    const feedChunk = () => { ctx.currentTime += 0.01; p.feed(pcm16(480)); };
    for (let i = 0; i < 6; i++) feedChunk();
    for (let renewal = 1; renewal <= 10; renewal++) {
      const gapClock = ctx.currentTime;
      await vi.advanceTimersByTimeAsync(renewal === 1 ? 3_000 : WEBKITGTK_RENEWAL_INTERVAL_MS);
      expect(ctx.suspend).toHaveBeenCalledTimes(renewal);
      expect(ctx.state).toBe('suspended');   // the renewal is in its gap
      // Chunks arriving during the gap: the decode output path schedules
      // them on the frozen clock, deepening the queue by the gap.
      for (let i = 0; i < 5; i++) {
        (p as any).schedule(ctx.createBuffer(1, 480, SAMPLE_RATE));
      }
      expect(ctx.currentTime).toBe(gapClock);   // still suspended
      // The suspend completes; the renewal continuation resumes, trims the
      // gap back out of the queue and re-arms.
      gapResolvers.shift()!();
      await vi.advanceTimersByTimeAsync(0);
      expect(ctx.state).toBe('running');
      // The queue is back at its priming target — the gap was not added,
      // and after 10 renewals it still has not accumulated.
      expect(p.stats().bufferDepthMs).toBeLessThanOrEqual(FLOOR_MS + 10);
      // Playback keeps running: feed the chunks that follow the gap.
      for (let i = 0; i < 5; i++) feedChunk();
    }
    expect(ctx.resume).toHaveBeenCalledTimes(10);
    p.stop();
  });

  it('never turns the sound back on when LIVE is switched off during a renewal', async () => {
    stubUserAgent(WEBKITGTK_UA);
    const gapResolvers: Array<() => void> = [];
    ctx.suspend = vi.fn().mockImplementation(() => {
      ctx.state = 'suspended';
      return new Promise<void>((resolve) => { gapResolvers.push(resolve); });
    });
    const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
    await vi.advanceTimersByTimeAsync(3_000);
    expect(ctx.suspend).toHaveBeenCalledTimes(1);   // renewal in its gap
    p.stop();                                       // LIVE off mid-renewal
    expect(ctx.close).toHaveBeenCalledTimes(1);
    // LIVE back on a FRESH context before the killed renewal's suspend
    // completes: its late continuation must not touch the fresh context —
    // above all it must not replace the fresh chain's renewal timer.
    const ctx2: any = {
      ...ctx,
      state: 'suspended',
      resume: vi.fn(() => { ctx2.state = 'running'; return Promise.resolve(); }),
      suspend: vi.fn(() => {
        ctx2.state = 'suspended';
        return new Promise<void>((resolve) => { gapResolvers.push(resolve); });
      }),
      close: vi.fn().mockResolvedValue(undefined),
    };
    (globalThis as any).AudioContext = function () { return ctx2; } as any;
    p.start(); p.feed(pcm16(480));
    expect(ctx2.resume).toHaveBeenCalledTimes(1);   // the gesture resume only
    gapResolvers.shift()!();                        // the killed suspend completes late
    await vi.advanceTimersByTimeAsync(0);
    // No resume on the closed context, and the fresh chain's first renewal
    // still fires on schedule.
    expect(ctx.resume).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(3_000);
    expect(ctx2.suspend).toHaveBeenCalledTimes(1);
    gapResolvers.shift()!();
    await vi.advanceTimersByTimeAsync(0);
    expect(ctx2.state).toBe('running');
    // The only live timer fires 300 s later — no early extra renewal armed
    // by the late continuation of the chain killed by stop().
    await vi.advanceTimersByTimeAsync(WEBKITGTK_RENEWAL_INTERVAL_MS - 1);
    expect(ctx2.suspend).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(ctx2.suspend).toHaveBeenCalledTimes(2);
    gapResolvers.shift()!();
    await vi.advanceTimersByTimeAsync(0);
    p.stop();
  });

  it('keeps the renewal chain alive when suspend() never settles', async () => {
    // A suspend() whose promise never resolves must not end the renewal
    // chain: the next timer is armed before the await, so the following
    // renewal still runs on the interval.
    stubUserAgent(WEBKITGTK_UA);
    ctx.suspend = vi.fn().mockImplementation(() => new Promise<void>(() => {}));   // never settles
    const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
    await vi.advanceTimersByTimeAsync(3_000);
    expect(ctx.suspend).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(WEBKITGTK_RENEWAL_INTERVAL_MS - 1);
    expect(ctx.suspend).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(ctx.suspend).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(WEBKITGTK_RENEWAL_INTERVAL_MS);
    expect(ctx.suspend).toHaveBeenCalledTimes(3);
    p.stop();
  });

  it('re-invokes resume() from start() even while an earlier resume() is still pending (Chrome)', () => {
    // MOR-6243 P1 regression: in Chrome a resume() without a user gesture can
    // stay pending for good; the LIVE press re-invokes start() inside a
    // gesture and MUST issue a fresh resume() — coalescing the second call
    // into the pending one leaves the context silent.
    stubUserAgent(CHROME_UA);
    ctx.state = 'suspended';
    ctx.resume = vi.fn().mockImplementation(() => new Promise<void>(() => {}));   // never settles
    const p = new RxPlayer();
    p.start();
    expect(ctx.resume).toHaveBeenCalledTimes(1);
    p.start();   // the gesture nudge: a second resume() must go out
    expect(ctx.resume).toHaveBeenCalledTimes(2);
    p.stop();
  });

  // Hidden window: the renewal still runs (playback continues in the
  // background, so the margin keeps draining), but it does NOT trim the
  // background backlog — the wide background bounds of MOR-3965 are
  // deliberate; the foreground trim on the way back handles the rest.
  it('renews while hidden but leaves the background backlog alone', async () => {
    stubUserAgent(WEBKITGTK_UA);
    setHidden(true);
    try {
      const p = new RxPlayer(); p.start();
      ctx.currentTime = 0;
      for (let i = 0; i < 100; i++) p.feed(pcm16(480));   // ~1 s backlog at the background floor
      const depthBefore = p.stats().bufferDepthMs;
      expect(depthBefore).toBeGreaterThan(300);   // beyond the foreground ceiling
      await vi.advanceTimersByTimeAsync(3_000);
      expect(ctx.suspend).toHaveBeenCalledTimes(1);
      expect(ctx.resume).toHaveBeenCalledTimes(1);
      expect(p.stats().bufferDepthMs).toBe(depthBefore);   // untouched
      p.stop();
    } finally {
      delete (document as any).hidden;
    }
  });
});

describe('RxPlayer kept context across automatic stops (MOR-7168)', () => {
  it('keeps one context across a kept stop and restart, dropping the queued sound', () => {
    let constructions = 0;
    const factory = (globalThis as any).AudioContext;
    (globalThis as any).AudioContext = function () { constructions++; return factory(); } as any;
    try {
      const p = new RxPlayer();
      p.start();
      expect(constructions).toBe(1);
      ctx.currentTime = 0;
      p.feed(pcm16(480));
      const scheduled = ctx._lastSrc;
      expect(scheduled.start).toHaveBeenCalledTimes(1);
      // The link drops while LIVE is still wanted: stop playing, keep the graph.
      p.stop({ keepContext: true });
      expect(ctx.close).not.toHaveBeenCalled();
      expect(p.active).toBe(true);
      expect(p.kept).toBe(true);
      // Nothing queued before the cut may be heard after it.
      expect(scheduled.stop).toHaveBeenCalledTimes(1);
      // The link returns: the same context goes on, counters start over.
      p.start();
      expect(p.kept).toBe(false);
      expect(constructions).toBe(1);
      ctx.currentTime = 10;
      p.feed(pcm16(480));
      expect(ctx._lastSrc.start).toHaveBeenCalledTimes(1);
      expect(p.stats().playback.scheduledFrames).toBe(1);
      // LIVE off afterwards still closes.
      p.stop();
      expect(ctx.close).toHaveBeenCalledTimes(1);
    } finally {
      (globalThis as any).AudioContext = factory;
    }
  });

  it('closes a kept context on explicit stop (LIVE off during the outage)', () => {
    const p = new RxPlayer();
    p.start();
    p.feed(pcm16(480));
    p.stop({ keepContext: true });
    expect(p.active).toBe(true);
    expect(ctx.close).not.toHaveBeenCalled();
    p.stop();
    expect(p.active).toBe(false);
    expect(ctx.close).toHaveBeenCalledTimes(1);
  });

  it('leaves a live non-kept context alone when start meets it interrupted', () => {
    let constructions = 0;
    const factory = (globalThis as any).AudioContext;
    (globalThis as any).AudioContext = function () { constructions++; return factory(); } as any;
    try {
      const p = new RxPlayer();
      p.start();
      expect(p.kept).toBe(false);
      // iOS reports 'interrupted' mid-session and resumes by itself.
      ctx.state = 'interrupted';
      p.start();
      expect(constructions).toBe(1);
      expect(ctx.close).not.toHaveBeenCalled();
      expect(p.kept).toBe(false);
      expect(p.active).toBe(true);
      p.stop();
    } finally {
      (globalThis as any).AudioContext = factory;
    }
  });

  it('keeps a kept interrupted context for a later gesture, and replaces a kept closed one', async () => {
    let constructions = 0;
    const factory = (globalThis as any).AudioContext;
    (globalThis as any).AudioContext = function () { constructions++; return factory(); } as any;
    try {
      const p = new RxPlayer();
      p.start();
      // Park it, then iOS reports 'interrupted' mid-session.
      p.stop({ keepContext: true });
      expect(p.kept).toBe(true);
      expect(ctx.close).not.toHaveBeenCalled();
      ctx.state = 'interrupted';
      // The next start keeps the operator's context — never closes it — and
      // does not resume it by itself: only a gesture may do that.
      p.start();
      expect(constructions).toBe(1);
      expect(ctx.close).not.toHaveBeenCalled();
      expect(p.kept).toBe(false);
      expect(p.active).toBe(true);
      expect(ctx.resume).not.toHaveBeenCalled();
      // A tap brings the sound back through the same resume path.
      window.dispatchEvent(new Event('pointerdown'));
      expect(p.stats().playback.resumeOutcome).toBe('pending');
      await Promise.resolve();
      await Promise.resolve();
      expect(ctx.resume).toHaveBeenCalledTimes(1);
      expect(p.stats().playback.resumeOutcome).toBe('resolved');
      // A kept context that reached 'closed' is replaced instead.
      p.stop({ keepContext: true });
      ctx.state = 'closed';
      p.start();
      expect(ctx.close).toHaveBeenCalledTimes(1);
      expect(constructions).toBe(2);
      // The fake is shared by every construction: a fresh context runs.
      ctx.state = 'running';
      expect(p.active).toBe(true);
      p.stop();
    } finally {
      (globalThis as any).AudioContext = factory;
    }
  });

  it('keeps resume listeners attached across kept stops without doubling them', () => {
    const add = vi.spyOn(document, 'addEventListener');
    const remove = vi.spyOn(document, 'removeEventListener');
    try {
      const p = new RxPlayer();
      p.start();
      p.stop({ keepContext: true });
      p.start();
      p.stop({ keepContext: true });
      p.start();
      const added = add.mock.calls.filter(([event]) => event === 'visibilitychange');
      expect(added.length).toBe(1);
      expect(remove.mock.calls.filter(([event]) => event === 'visibilitychange')).toEqual([]);
      p.stop();
      expect(remove).toHaveBeenCalledWith('visibilitychange', added[0][1]);
    } finally {
      add.mockRestore();
      remove.mockRestore();
    }
  });

  it('runs no renewal timer while kept stopped, and renews again after the restart', async () => {
    const WEBKITGTK_UA =
      'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.4 Safari/605.1.15';
    Object.defineProperty(navigator, 'userAgent', { configurable: true, get: () => WEBKITGTK_UA });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    ctx.suspend = vi.fn().mockImplementation(() => {
      ctx.state = 'suspended';
      return Promise.resolve();
    });
    ctx.resume = vi.fn().mockImplementation(() => {
      ctx.state = 'running';
      return Promise.resolve();
    });
    try {
      const p = new RxPlayer(); p.start(); p.feed(pcm16(480));
      p.stop({ keepContext: true });
      expect(ctx.close).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(400_000);
      expect(ctx.suspend).not.toHaveBeenCalled();
      p.start(); p.feed(pcm16(480));
      await vi.advanceTimersByTimeAsync(3_000);
      expect(ctx.suspend).toHaveBeenCalledTimes(1);
      p.stop();
    } finally {
      vi.useRealTimers();
      delete (navigator as any).userAgent;
    }
  });

  it('a kept stop during the renewal suspend never trims the restarted queue but still resumes', async () => {
    const WEBKITGTK_UA =
      'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.4 Safari/605.1.15';
    Object.defineProperty(navigator, 'userAgent', { configurable: true, get: () => WEBKITGTK_UA });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    let releaseSuspend!: () => void;
    // The context stays 'running' until the pending suspend settles, after
    // the restart: only the renewal's own resume can bring it back then.
    ctx.suspend = vi.fn().mockImplementation(() => new Promise<void>((resolve) => {
      releaseSuspend = () => { ctx.state = 'suspended'; resolve(); };
    }));
    ctx.resume = vi.fn().mockImplementation(() => {
      ctx.state = 'running';
      return Promise.resolve();
    });
    try {
      const p = new RxPlayer();
      p.start();
      p.feed(pcm16(480));
      await vi.advanceTimersByTimeAsync(3_000);
      expect(ctx.suspend).toHaveBeenCalledTimes(1);
      // The link drops and returns while the renewal suspend is in flight.
      p.stop({ keepContext: true });
      p.start();
      ctx.currentTime = 10;
      for (let i = 0; i < 10; i++) p.feed(pcm16(480));
      const tail = ctx._lastSrc;
      const droppedBefore = p.stats().droppedFrames;
      expect(ctx.resume).not.toHaveBeenCalled();
      releaseSuspend();
      await vi.advanceTimersByTimeAsync(0);
      // The restarted queue is intact, and the late suspend did not leave
      // the kept context suspended.
      expect(tail.stop).not.toHaveBeenCalled();
      expect(p.stats().droppedFrames).toBe(droppedBefore);
      expect(ctx.resume).toHaveBeenCalled();
      expect(ctx.state).toBe('running');
      p.stop();
    } finally {
      vi.useRealTimers();
      delete (navigator as any).userAgent;
    }
  });

  it('a kept stop with no restart never trims the queue fed afterwards', async () => {
    const WEBKITGTK_UA =
      'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.4 Safari/605.1.15';
    Object.defineProperty(navigator, 'userAgent', { configurable: true, get: () => WEBKITGTK_UA });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    let releaseSuspend!: () => void;
    ctx.suspend = vi.fn().mockImplementation(
      () => new Promise<void>((resolve) => { releaseSuspend = resolve; }),
    );
    try {
      const p = new RxPlayer();
      p.start();
      p.feed(pcm16(480));
      await vi.advanceTimersByTimeAsync(3_000);
      expect(ctx.suspend).toHaveBeenCalledTimes(1);
      // Stopped and never restarted: the suspend lands late, but the queue
      // fed onto the parked context afterwards is not its backlog to trim.
      // (The fake suspend leaves the state alone so the feed schedules.)
      p.stop({ keepContext: true });
      ctx.currentTime = 10;
      for (let i = 0; i < 10; i++) p.feed(pcm16(480));
      const tail = ctx._lastSrc;
      const droppedBefore = p.stats().droppedFrames;
      releaseSuspend();
      await vi.advanceTimersByTimeAsync(0);
      expect(tail.stop).not.toHaveBeenCalled();
      expect(p.stats().droppedFrames).toBe(droppedBefore);
      p.stop();
    } finally {
      vi.useRealTimers();
      delete (navigator as any).userAgent;
    }
  });
});

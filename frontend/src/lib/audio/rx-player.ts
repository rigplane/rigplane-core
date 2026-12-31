/**
 * RX Audio Player — decodes Opus/PCM16 frames and plays via AudioContext.
 *
 * Graph (per #753, output stage MOR-4210):
 *   source → preGain(afLevelToRxGain(volume)) → ChannelSplitter(2)
 *                                 ├─ [0] → mainGain → mainPanner ─┐
 *                                 └─ [1] → subGain  → subPanner  ─┴→ limiterIn → limiter → destination
 *
 * - MAIN/SUB focus and stereo split are controlled via setFocus /
 *   setSplitStereo / setChannelGainDb (wired from AudioManager.setAudioConfig).
 * - For mono input (no dual-watch) the splitter's channel [1] is silent per
 *   the WebAudio spec — SUB audio simply doesn't contribute, which is correct.
 * - ``volume`` is the AF level 0..RX_AF_LEVEL_MAX; 0..1 is the old linear
 *   pre-routing level, above 1 it is makeup gain up to +20 dB (MOR-4210).
 */

import {
  CODEC_OPUS,
  CODEC_PCM16,
  SAMPLE_RATE,
  parseRxHeader,
  type RxTimeline,
} from './constants';
import { isWebKitGtkEngine } from './audio-engine';

export type RxAudioFocus = 'main' | 'sub' | 'both';

export interface RxPlaybackDiagnostics {
  schemaVersion: 1;
  contextState: 'unavailable' | 'running' | 'suspended' | 'closed' | 'interrupted' | 'unknown';
  sampleRate: number | null;
  receivedFrames: number;
  validFrames: number;
  decodedFrames: number;
  pcmPeak: number | null;
  scheduledFrames: number;
  suspendedDrops: number;
  resumeOutcome: 'not_attempted' | 'pending' | 'resolved' | 'rejected';
  lastResumeError: string | null;
}

function emptyPlayback(): RxPlaybackDiagnostics {
  return {
    schemaVersion: 1, contextState: 'unavailable', sampleRate: null,
    receivedFrames: 0, validFrames: 0, decodedFrames: 0, pcmPeak: null,
    scheduledFrames: 0, suspendedDrops: 0, resumeOutcome: 'not_attempted', lastResumeError: null,
  };
}

const MAX_COUNTER = 0xffffffff;
const MAX_DIAGNOSTIC_FRAMES = 5760;
const DIAGNOSTIC_MAX_AGE_MS = 2000;

// Wider jitter bounds while the page is hidden (MOR-3965). Mobile browsers
// throttle a background tab's WS delivery into bursts; with the foreground
// ceiling most of each burst would start beyond now+ceiling and be dropped
// (heard as heavy stutter). Background latency does not matter, so absorb
// bursts up to BACKGROUND_CEILING_SEC instead. The setJitterBounds values
// stay authoritative whenever they are already wider than these constants.
const BACKGROUND_FLOOR_SEC = 0.4;
const BACKGROUND_CEILING_SEC = 4.0;

// Delivery stalls (MOR-4221). Playback is scheduled on the audio clock, so it
// keeps running while the page's main thread is starved (macOS App Nap, an
// unfocused WKWebView, a throttled background tab); what breaks is the frames
// arriving late and then all at once. A burst longer than the ceiling used to
// be dropped down to the ceiling, and a stall longer than the buffered lead
// ran the buffer dry, so every stall was heard as a gap. A gap between two
// scheduled frames of at least STALL_MIN_SEC (measured on the audio clock,
// which does not stall) is a delivery stall; the player then keeps the late
// burst: the ceiling widens to floor + the longest stall seen + margin, and
// the kept burst deepens the buffer by the stall, so the next stall of that
// size no longer runs it dry. Without a stall the configured bounds apply as
// before; the stall resets on flush(), stop() and when the page is back in
// the foreground (the existing trim).
const STALL_MIN_SEC = 0.25;
const STALL_MAX_SEC = 2.0;
const STALL_CEILING_MARGIN_SEC = 0.25;

// Frames with a position (type 0x12, MOR-6858) play at that position; see
// _scheduleTimed(). Audio that comes late by up to a limit is played when
// nothing else is left, because a short delay is better than silence: 1 s, more
// while the page is unfocused (STALL_MAX_SEC) or hidden (BACKGROUND_CEILING_SEC).
const TIMED_LATE_LIMIT_SEC = 1.0;
// Audio that came late in one burst reaches this limit ahead of the clock; what is
// further ahead by this much more is not scheduled.
const TIMED_AHEAD_MARGIN_SEC = 0.5;
// Lateness counts from the fastest transit in the last one or two of these,
// measured in received media, so that an outage does not forget it.
const TIMED_TRANSIT_SEC = 15;
// Nothing but too late audio for this long: the path itself became slower. A pause
// of TIMED_OUTAGE_SEC in between starts the count again.
const TIMED_SLOWER_PATH_SEC = 2.0;
const TIMED_OUTAGE_SEC = 1.0;
// Delay that nobody needed for this long is taken back by one skip.
const TIMED_SPARE_WINDOW_SEC = 3.0;
const TIMED_SPARE_SEC = 0.1;
// The burst after a stall says nothing about spare delay.
const TIMED_BURST_SEC = 0.5;
// An unfocused page keeps the delay of its last delivery stall for this long.
const TIMED_STALL_MEMORY_SEC = 30;

// WebKitGTK context renewal (MOR-6243). WebKitGTK 2.54.4+ paces web-audio
// chunks by the system clock with sound-card clock correction off; a sound
// card running faster than the system clock eats the ~36 ms playback margin
// until every chunk lands too late and is dropped while the AudioContext
// still reports "running". One suspend()+resume() renewal rebuilds the
// margin (a gap of up to about 132 ms). Interval derivation: the smallest
// margin measured after a renewal is 23 ms, the usual is 48 ms; 300 s
// covers a sound card 75 ppm fast at 23 ms and 160 ppm fast at 48 ms.
// Only WebKitGTK renews; every other engine behaves byte for byte as before.
export const WEBKITGTK_RENEWAL_INTERVAL_MS = 300_000;
// The first renewal runs a few seconds after the first scheduled chunk, so a
// player that never starts playing is never suspended.
const WEBKITGTK_FIRST_RENEWAL_MS = 3_000;

// A scheduled buffer source and its slot on the context clock — the pending
// backlog _trimToForegroundBounds() walks on the hidden→visible transition.
type ScheduledSource = {
  src: AudioBufferSourceNode;
  start: number;
  duration: number;
};

/** Playback by position; times in seconds of the context clock. */
type TimedPath = {
  incarnation: number;
  generation: number;
  offset: number;  // a position plays at position + offset
  end: number;  // audio before this position is not played: scheduled, or skipped
  received: number;  // position after the last received audio
  leastTransit: number;  // smallest (arrival - position) of the current stretch
  previousTransit: number;  // and of the stretch before it
  transitMedia: number;  // media received in the current stretch
  lateSince: number | null;  // since when everything came too late
  spareFrom: number;  // start of the current window of the spare delay watch
  spareLead: number;  // smallest lead in it
  stallUntil: number;
};

type DecodedObservation = {
  channelCount: number;
  frameCount: number;
  channels: { rms: number; peak: number }[];
};

function finiteOrNull(value: number | undefined): number | null {
  return value !== undefined && Number.isFinite(value) ? value : null;
}
const RESUME_ERROR_NAMES = new Set([
  'NotAllowedError', 'InvalidStateError', 'NotSupportedError', 'AbortError', 'SecurityError', 'UnknownError',
]);

function dbToLinear(db: number): number {
  if (!Number.isFinite(db) || db <= -80) return 0;
  return Math.pow(10, db / 20);
}

/** Top of the browser RX AF level (LIVE monitor): 1 is unity gain, the range
 *  above it is makeup gain up to `RX_MAKEUP_GAIN_MAX` (MOR-4210). */
export const RX_AF_LEVEL_MAX = 2;

/** Makeup gain at AF level RX_AF_LEVEL_MAX: +20 dB (MOR-4210). */
const RX_MAKEUP_GAIN_MAX_DB = 20;
export const RX_MAKEUP_GAIN_MAX = dbToLinear(RX_MAKEUP_GAIN_MAX_DB);

/** AF level → preGain. 0..1 stays linear (the pre-MOR-4210 mapping, so 1 is
 *  exact unity); 1..RX_AF_LEVEL_MAX rises evenly in dB up to
 *  RX_MAKEUP_GAIN_MAX. */
export function afLevelToRxGain(level: number): number {
  if (!Number.isFinite(level) || level <= 0) return 0;
  if (level <= 1) return level;
  const above = Math.min(level, RX_AF_LEVEL_MAX) - 1;
  return dbToLinear((above / (RX_AF_LEVEL_MAX - 1)) * RX_MAKEUP_GAIN_MAX_DB);
}

/** A StereoPannerNode at pan 0 sends mono input to each ear at cos(pi/4)
 *  (Web Audio equal-power law, about -3 dB); the channel gain multiplies by
 *  this to play the centred channel at its own level (MOR-4210). */
const CENTRE_PAN_COMPENSATION = Math.SQRT2;

// Output soft limiter (MOR-4210). A WaveShaperNode reads its curve over
// input [-1, 1] and holds the end values beyond it, so limiterIn scales the
// mix by 1/LIMITER_HEADROOM and the curve maps u to softLimit(u * headroom).
// softLimit is the identity up to LIMITER_KNEE and then bends smoothly
// (matching slope at the knee) towards LIMITER_CEILING, which it never
// reaches: no output sample exceeds 0 dBFS at any gain.
const LIMITER_KNEE = 0.5;      // -6 dBFS
const LIMITER_CEILING = 0.99;  // -0.09 dBFS
const LIMITER_HEADROOM = 4;
const LIMITER_CURVE_POINTS = 4097;

function softLimit(x: number): number {
  const magnitude = Math.abs(x);
  if (magnitude <= LIMITER_KNEE) return x;
  const span = LIMITER_CEILING - LIMITER_KNEE;
  return Math.sign(x) * (LIMITER_KNEE + span * Math.tanh((magnitude - LIMITER_KNEE) / span));
}

export function softLimitCurve(): Float32Array<ArrayBuffer> {
  const curve = new Float32Array(LIMITER_CURVE_POINTS);
  const mid = (LIMITER_CURVE_POINTS - 1) / 2;
  for (let k = 0; k < LIMITER_CURVE_POINTS; k++) {
    curve[k] = softLimit(((k - mid) / mid) * LIMITER_HEADROOM);
  }
  return curve;
}

export class RxPlayer {
  private ctx: AudioContext | null = null;
  private preGain: GainNode | null = null;
  private mainGain: GainNode | null = null;
  private subGain: GainNode | null = null;
  private mainPanner: StereoPannerNode | null = null;
  private subPanner: StereoPannerNode | null = null;
  private splitter: ChannelSplitterNode | null = null;
  private limiterIn: GainNode | null = null;
  private limiter: WaveShaperNode | null = null;
  private decoder: AudioDecoder | null = null;
  private nextPlayTime = 0;
  private opusTs = 0;
  // Codec byte of the previously fed frame — detects a mid-stream
  // adaptive egress switch (MOR-588, ADR §3.6).
  private lastCodec: number | null = null;
  private _volume = 1.0;

  // Routing state — applied whenever any of the nodes exist.
  private _focus: RxAudioFocus = 'both';
  private _splitStereo = false;
  private _mainGainDb = 0;
  private _subGainDb = 0;

  // Jitter buffer bounds (seconds) — defaults match env_config defaults
  // (50 ms floor / 300 ms ceiling). Configurable via setJitterBounds().
  private _floorSec = 0.05;
  private _ceilingSec = 0.30;

  // Count of frames dropped because the context was suspended (autoplay
  // policy). Surfaced via console.warn so a silent no-audio state is
  // observable instead of invisible. Reset once the context resumes.
  private _droppedSuspendedFrames = 0;
  private _resumeListenersAttached = false;

  // Link-quality counters for the periodic audio_stats uplink (MOR-585,
  // ADR §3.6). Real playback underruns (the jitter buffer ran dry while
  // playing — NOT the priming rebase after start()/flush()) plus all
  // frames the player dropped (suspended context, jitter ceiling).
  // Cumulative since start(); reset on stop().
  private _underruns = 0;
  private _droppedFrames = 0;
  // Delivery-stall tracking (see STALL_MIN_SEC): the audio-clock time of the
  // previous schedule() call and the longest stall since it was last reset.
  private _lastScheduleAt: number | null = null;
  private _stallSec = 0;
  // Scheduled-but-not-yet-ended buffer sources (MOR-3965). Entries remove
  // themselves on 'ended'; stop() clears the list with the context.
  private _scheduledSrcs: ScheduledSource[] = [];
  // Playback by position (MOR-6858); null while frames carry none.
  private _timed: TimedPath | null = null;
  private lastTimed: boolean | null = null;
  // Positions given to the Opus decoder and not answered yet, oldest first. The
  // decoder's own timestamps run on over a lost frame, so they cannot be used.
  private _opusWaiting: { timeline: RxTimeline; rate: number }[] = [];
  private _opusFed: RxTimeline | null = null;
  private _playback = emptyPlayback();
  private _resumeAttempt = 0;
  // WebKitGTK context renewal (MOR-6243): start() sets _renewalEngine for
  // WebKitGTK on Linux; the chained timer is armed on the first scheduled
  // chunk (playback actually started) and cleared by stop().
  private _renewalEngine = false;
  private _renewalStarted = false;
  private _renewalTimer: ReturnType<typeof setTimeout> | null = null;
  private _decodedObservation: DecodedObservation | null = null;
  private _decodedObservedAt: number | null = null;

  constructor(private readonly diagnosticEnabled = false) {}

  diagnosticSnapshot() {
    if (!this.diagnosticEnabled) return null;
    const observation = this._decodedObservation;
    const age = this._decodedObservedAt === null ? null
      : finiteOrNull(Math.max(0, performance.now() - this._decodedObservedAt));
    const fresh = observation !== null && age !== null && age <= DIAGNOSTIC_MAX_AGE_MS;
    return {
      ...this.stats(),
      decodedStatus: observation === null ? 'unavailable' : fresh ? 'fresh' : 'expired',
      decodedAgeMs: age === null ? null : Math.min(MAX_COUNTER, Math.round(age)),
      preRouting: fresh && observation ? {
        channelCount: observation.channelCount, frameCount: observation.frameCount,
        channels: observation.channels.map(channel => ({ ...channel })),
      } : null,
      volume: finiteOrNull(this._volume), focus: this._focus, splitStereo: this._splitStereo,
      preGain: finiteOrNull(this.preGain?.gain.value),
      mainGain: finiteOrNull(this.mainGain?.gain.value),
      subGain: finiteOrNull(this.subGain?.gain.value),
      sinkSelection: this.ctx === null ? 'unavailable'
        : typeof (this.ctx as AudioContext & { setSinkId?: unknown }).setSinkId === 'function'
          ? 'supported' : 'unsupported',
    };
  }

  get volume(): number {
    return this._volume;
  }

  set volume(v: number) {
    this._volume = Math.max(0, Math.min(RX_AF_LEVEL_MAX, v));
    if (this.preGain) this.preGain.gain.value = afLevelToRxGain(this._volume);
  }

  get focus(): RxAudioFocus {
    return this._focus;
  }

  get splitStereo(): boolean {
    return this._splitStereo;
  }

  get mainGainDb(): number {
    return this._mainGainDb;
  }

  get subGainDb(): number {
    return this._subGainDb;
  }

  setFocus(focus: RxAudioFocus): void {
    if (focus !== 'main' && focus !== 'sub' && focus !== 'both') return;
    this._focus = focus;
    this._applyGraphState();
  }

  setSplitStereo(on: boolean): void {
    this._splitStereo = !!on;
    this._applyGraphState();
  }

  setChannelGainDb(channel: 'main' | 'sub', db: number): void {
    if (channel === 'main') this._mainGainDb = db;
    else if (channel === 'sub') this._subGainDb = db;
    this._applyGraphState();
  }

  /** Configure jitter buffer bounds. Call before first feed() — typically after
   *  capabilities are fetched. Values must be in milliseconds (positive integers). */
  setJitterBounds(floorMs: number, ceilingMs: number): void {
    this._floorSec = floorMs / 1000;
    this._ceilingSec = ceilingMs / 1000;
  }

  get active(): boolean {
    return this.ctx !== null && this.ctx.state !== 'closed';
  }

  /** Start (or resume) playback.
   *
   * MUST be called synchronously from a user-gesture handler (e.g. the LIVE
   * button click): WKWebView / mobile-Safari autoplay policy only honours
   * ``AudioContext.resume()`` when it runs inside the gesture's call stack.
   * Calling again on an existing context is a cheap idempotent resume — the
   * AudioManager re-invokes start() on ``audio_start`` and reconnect to keep
   * nudging a context that re-entered ``suspended``.
   */
  start(): void {
    if (this.ctx) {
      // A restart (audio_start, reconnect) is not a stall: the stream paused.
      this._lastScheduleAt = null;
      this._resume();
      return;
    }
    const Ctx = globalThis.AudioContext ?? (globalThis as any).webkitAudioContext;
    if (!Ctx) return;
    this.ctx = new Ctx({ sampleRate: SAMPLE_RATE });
    this.preGain = this.ctx.createGain();
    this.preGain.gain.value = afLevelToRxGain(this._volume);
    this.mainGain = this.ctx.createGain();
    this.subGain = this.ctx.createGain();
    this.mainPanner = this.ctx.createStereoPanner();
    this.subPanner = this.ctx.createStereoPanner();
    this.splitter = this.ctx.createChannelSplitter(2);
    this.limiterIn = this.ctx.createGain();
    this.limiterIn.gain.value = 1 / LIMITER_HEADROOM;
    this.limiter = this.ctx.createWaveShaper();
    this.limiter.curve = softLimitCurve();
    // Wire up the graph.
    this.preGain.connect(this.splitter);
    this.splitter.connect(this.mainGain, 0);
    this.splitter.connect(this.subGain, 1);
    this.mainGain.connect(this.mainPanner);
    this.subGain.connect(this.subPanner);
    this.mainPanner.connect(this.limiterIn);
    this.subPanner.connect(this.limiterIn);
    this.limiterIn.connect(this.limiter);
    this.limiter.connect(this.ctx.destination);
    this._applyGraphState();
    this.nextPlayTime = 0;
    this._attachResumeListeners();
    this._renewalEngine = isWebKitGtkEngine(
      typeof navigator !== 'undefined' ? navigator.userAgent : '',
    );
    this._resume();
  }

  stop(): void {
    this._resumeAttempt++;
    this._renewalEngine = false;
    this._renewalStarted = false;
    if (this._renewalTimer !== null) {
      clearTimeout(this._renewalTimer);
      this._renewalTimer = null;
    }
    this._playback = emptyPlayback();
    this._decodedObservation = null;
    this._decodedObservedAt = null;
    this.resetDecoder();
    this.lastCodec = null;
    this._detachResumeListeners();
    if (this.ctx) {
      this.ctx.close().catch(() => {});
      this.ctx = null;
      this.preGain = null;
      this.mainGain = null;
      this.subGain = null;
      this.mainPanner = null;
      this.subPanner = null;
      this.splitter = null;
      this.limiterIn = null;
      this.limiter = null;
    }
    this.nextPlayTime = 0;
    this.opusTs = 0;
    this.lastTimed = null;
    this._timed = null;
    this._droppedSuspendedFrames = 0;
    this._underruns = 0;
    this._droppedFrames = 0;
    this._scheduledSrcs = [];
    this._resetStall();
  }

  /** Link-quality snapshot for the periodic audio_stats uplink (MOR-585).
   *  bufferDepthMs is the audio currently scheduled ahead of playback —
   *  the live jitter-buffer depth; 0 when idle or stopped. */
  stats(): { underruns: number; bufferDepthMs: number; droppedFrames: number; playback: RxPlaybackDiagnostics } {
    let depthMs = 0;
    if (this.ctx) {
      const depth = (this.nextPlayTime - this.ctx.currentTime) * 1000;
      if (depth > 0) depthMs = Math.round(depth);
    }
    return {
      underruns: this._underruns,
      bufferDepthMs: depthMs,
      droppedFrames: this._droppedFrames,
      playback: {
        ...this._playback,
        contextState: this.ctx === null ? 'unavailable'
          : ['running', 'suspended', 'closed', 'interrupted'].includes(this.ctx.state)
            ? this.ctx.state as RxPlaybackDiagnostics['contextState'] : 'unknown',
        sampleRate: this.ctx && Number.isFinite(this.ctx.sampleRate)
          && this.ctx.sampleRate > 0 && this.ctx.sampleRate <= 384000
          ? this.ctx.sampleRate : null,
      },
    };
  }

  /** Best-effort resume of a suspended context. Safe to call repeatedly. */
  private _resume(): void {
    if (this.ctx && this.ctx.state === 'suspended') {
      const context = this.ctx;
      const attempt = ++this._resumeAttempt;
      this._playback.resumeOutcome = 'pending';
      this._playback.lastResumeError = null;
      context.resume().then(() => {
        if (this.ctx !== context || this._resumeAttempt !== attempt) return;
        this._playback.resumeOutcome = 'resolved';
        this._playback.lastResumeError = null;
      }, (error: unknown) => {
        if (this.ctx !== context || this._resumeAttempt !== attempt) return;
        const name = error && typeof error === 'object' && 'name' in error ? error.name : null;
        this._playback.resumeOutcome = 'rejected';
        this._playback.lastResumeError = typeof name === 'string' && RESUME_ERROR_NAMES.has(name)
          ? name : 'UnknownError';
      });
    }
  }

  /** One WebKitGTK renewal (MOR-6243): suspend()+resume() rebuilds the
   *  playback margin the system-clock pacing eats. The resume goes through
   *  _resume() — the same path start()/focus recovery use — so a rejected
   *  resume lands in the existing resume-failure reporting and a renewal
   *  never leaves the context suspended. While the context is suspended its
   *  clock stands still but decoded chunks keep landing on the frozen
   *  timeline, so every renewal would add its gap to the scheduled queue;
   *  the backlog trim (the hidden-window path) pulls the queue back to its
   *  priming target afterwards so renewals do not add up. While the window
   *  is hidden the background latency is irrelevant and the wide background
   *  bounds are deliberate (MOR-3965), so the backlog is left alone. The next
   *  renewal is armed BEFORE the suspend() await: a suspend() that never
   *  settles must not end the renewal chain (stop() still clears the timer,
   *  and the ctx check below still aborts this run after stop()). */
  private async _renewContext(): Promise<void> {
    const context = this.ctx;
    if (!context) return;
    this._armRenewal(WEBKITGTK_RENEWAL_INTERVAL_MS);
    if (context.state === 'running') {
      try { await context.suspend(); } catch { /* resume below either way */ }
    }
    if (this.ctx !== context) return;  // stop() ran while suspended
    this._resume();
    if (typeof document === 'undefined' || !document.hidden) {
      this._trimToBounds(this._floorSec);
    }
  }

  private _armRenewal(delayMs: number): void {
    if (this._renewalTimer !== null) clearTimeout(this._renewalTimer);
    this._renewalTimer = setTimeout(() => {
      this._renewalTimer = null;
      void this._renewContext();
    }, delayMs);
  }

  /** Resume-on-regain-focus handler: WKWebView re-suspends an AudioContext
   *  when the webview is backgrounded; resume it when we come back. On the
   *  hidden→visible transition also trim a background-built backlog back to
   *  the foreground bounds so the operator does not listen seconds behind
   *  (MOR-3965). Bound as an arrow property so add/removeEventListener see
   *  a stable reference. */
  private _onResumeEvent = (): void => {
    if (typeof document !== 'undefined' && !document.hidden) {
      // Back in the foreground the delivery stalls are over: forget them and
      // return to the configured latency.
      // The previous frame's time goes too: a burst that arrives after this
      // point must not re-record the stall that just ended.
      this._resetStall();
      this._trimToForegroundBounds();
    }
    this._resume();
  };

  /** MOR-6872: LIVE can be demanded with no press in this document — the
   *  remembered listening choice, restored by the runtime once the session is
   *  ready — and WKWebView / Safari keep a context suspended until
   *  ``resume()`` runs inside a user gesture. Neither ``focus`` nor
   *  ``visibilitychange`` comes when the window already has focus and the
   *  operator simply starts using the page, so a pointer or key gesture nudges
   *  a suspended context the same way. ``_resume()`` is a no-op while the
   *  context runs and never starts one. Bound as an arrow property so
   *  add/removeEventListener see a stable reference. */
  private _onGesture = (): void => { this._resume(); };

  private _attachResumeListeners(): void {
    if (this._resumeListenersAttached) return;
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', this._onResumeEvent);
    }
    if (typeof window !== 'undefined') {
      window.addEventListener('focus', this._onResumeEvent);
      window.addEventListener('pointerdown', this._onGesture, { passive: true });
      window.addEventListener('pointerup', this._onGesture, { passive: true });
      window.addEventListener('touchend', this._onGesture, { passive: true });
      window.addEventListener('keydown', this._onGesture, { passive: true });
    }
    this._resumeListenersAttached = true;
  }

  private _detachResumeListeners(): void {
    if (!this._resumeListenersAttached) return;
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', this._onResumeEvent);
    }
    if (typeof window !== 'undefined') {
      window.removeEventListener('focus', this._onResumeEvent);
      window.removeEventListener('pointerdown', this._onGesture);
      window.removeEventListener('pointerup', this._onGesture);
      window.removeEventListener('touchend', this._onGesture);
      window.removeEventListener('keydown', this._onGesture);
    }
    this._resumeListenersAttached = false;
  }

  /** Returns true when frames can be scheduled (context running). For ANY
   *  non-running state — 'suspended', WebKit 'interrupted', anything else —
   *  this counts the drop and warns naming the state, rather than silently
   *  dropping every frame, which previously made a stuck non-running context
   *  (no sound, blank scope) impossible to diagnose. MOR-4740: a
   *  non-'suspended' state (an 'interrupted' context after the session's
   *  first mic capture) used to fall through here with no counter and no
   *  warn — minutes of silence while frames kept arriving. Playback
   *  behaviour is unchanged: only 'suspended' re-attempts resume(), exactly
   *  as before. */
  private _ensureRunning(): boolean {
    if (!this.ctx) return false;
    if (this.ctx.state === 'running') {
      this._droppedSuspendedFrames = 0;
      return true;
    }
    const state = this.ctx.state;
    // The clock stands still while the audio goes on: its positions start anew.
    this._timed = null;
    if (state === 'suspended') this._resume();
    this._droppedSuspendedFrames++;
    this._droppedFrames++;
    this._playback.suspendedDrops = Math.min(MAX_COUNTER, this._playback.suspendedDrops + 1);
    if (this._droppedSuspendedFrames <= 3 || this._droppedSuspendedFrames % 200 === 0) {
      console.warn(
        `RxPlayer: AudioContext ${state} — dropped ${this._droppedSuspendedFrames} frame(s)` +
        (state === 'suspended' ? ', retrying resume()' : '') +
        '. Audio needs a user gesture (click LIVE).',
      );
    }
    return false;
  }

  /** Feed a raw binary frame from WS. Returns true when the player accepts it
   *  as a playable RX audio frame (a parseable RX header with a supported
   *  format) — otherwise the packet is not a stream and must not end a LIVE
   *  request's first-frame wait. */
  feed(buffer: ArrayBuffer): boolean {
    this._playback.receivedFrames = Math.min(MAX_COUNTER, this._playback.receivedFrames + 1);
    const hdr = parseRxHeader(buffer);
    if (!hdr) return false;
    // MOR-1822: a valid header with an unsupported codec reaches no playback
    // branch below, so it must not read as the first frame either — the
    // request is still waiting for audio.
    const supported = (hdr.codec === CODEC_PCM16 || hdr.codec === CODEC_OPUS)
      && (hdr.channels === 1 || hdr.channels === 2) && hdr.sampleRate > 0 && hdr.payload.byteLength > 0
      && (hdr.codec !== CODEC_PCM16 || hdr.payload.byteLength % (2 * hdr.channels) === 0);
    if (!supported) return false;
    this._playback.validFrames = Math.min(MAX_COUNTER, this._playback.validFrames + 1);

    if (this.lastCodec !== null && hdr.codec !== this.lastCodec) {
      // Mid-stream adaptive egress switch (MOR-588, ADR §3.6): the
      // server starts a FRESH Opus encoder stream on every PCM16↔Opus
      // switch, so the WebCodecs decoder must be re-initialised —
      // feeding a new stream into stale decoder state yields garbage.
      // The playback schedule (nextPlayTime) is intentionally NOT
      // rebased: decoded frames keep landing on the same timeline, so
      // the switch stays seamless.
      this.resetDecoder();
    }
    this.lastCodec = hdr.codec;
    const timed = hdr.timeline !== null;
    if (this.lastTimed !== null && timed !== this.lastTimed) {
      // The station changed between frames with and without a position.
      this.resetDecoder();
      this._timed = null;
    }
    this.lastTimed = timed;

    if (hdr.codec === CODEC_PCM16) {
      this.playPcm16(hdr.payload, hdr.sampleRate, hdr.channels, hdr.timeline);
    } else if (hdr.codec === CODEC_OPUS) {
      this.decodeOpus(hdr.payload, hdr.sampleRate, hdr.channels, hdr.timeline);
    }
    return true;
  }

  /** Close the Opus decoder (if any) and restart its timestamp clock —
   *  the next Opus frame lazily configures a fresh decoder. */
  private resetDecoder(): void {
    if (this.decoder) {
      try { this.decoder.close(); } catch { /* ok */ }
      this.decoder = null;
    }
    this.opusTs = 0;
    this._opusWaiting = [];
    this._opusFed = null;
  }

  /** Flush pipeline (e.g. on reconnect): stop every still-tracked pending
   *  source so the previous session cannot keep playing under the fresh
   *  schedule, drop the backlog WITHOUT counting it as dropped frames (the
   *  session is gone — nothing audible was skipped), then re-prime. */
  flush(): void {
    for (const entry of this._scheduledSrcs) {
      try { entry.src.stop(); } catch { /* already ended */ }
    }
    this._scheduledSrcs = [];
    this._resetStall();
    // A decoder that still holds pending background work would otherwise
    // deliver old audio into the freshly flushed timeline; the next Opus
    // frame lazily configures a fresh one.
    this.resetDecoder();
    this._timed = null;
    this.nextPlayTime = 0;
  }

  private _resetStall(): void {
    this._lastScheduleAt = null;
    this._stallSec = 0;
  }

  // ── PCM16 playback ──

  private playPcm16(payload: Uint8Array, sr: number, ch: number, timeline: RxTimeline | null): void {
    if (!this.ctx || !this.preGain) return;
    if (!this._ensureRunning()) return;
    const channels = ch === 2 ? 2 : 1;
    const frameCount = Math.floor(payload.byteLength / (2 * channels));
    if (frameCount <= 0) return;

    const int16 = new Int16Array(payload.buffer, payload.byteOffset, frameCount * channels);
    const buf = this.ctx.createBuffer(channels, frameCount, sr > 0 ? sr : SAMPLE_RATE);
    for (let c = 0; c < channels; c++) {
      const data = buf.getChannelData(c);
      for (let i = 0; i < frameCount; i++) {
        data[i] = int16[i * channels + c] / 32768.0;
      }
    }
    if ((ch === 1 || ch === 2) && sr > 0 && payload.byteLength === frameCount * channels * 2) {
      this._recordDecoded(buf);
    }
    if (timeline) this._scheduleTimed(buf, timeline, sr);
    else this.schedule(buf);
  }

  // ── Opus decode ──

  private decodeOpus(payload: Uint8Array, sr: number, ch: number, timeline: RxTimeline | null): void {
    if (!this.ctx || !this.preGain) return;
    if (!this._ensureRunning()) return;
    if (typeof AudioDecoder === 'undefined') return;

    if (timeline) {
      const fed = this._opusFed;
      if (fed && fed.incarnation === timeline.incarnation && fed.generation === timeline.generation
        && timeline.start <= fed.start) {
        this._droppedFrames++;  // a decoder takes each frame once, in order
        return;
      }
    }

    if (!this.decoder) {
      const ctx = this.ctx;
      this.opusTs = 0;
      this._opusWaiting = [];
      const decoder: AudioDecoder = new AudioDecoder({
        output: (audioData: AudioData) => {
          // Output of a decoder that was reset or replaced (flush, codec
          // switch) must not reach the playback timeline.
          if (this.decoder !== decoder) { audioData.close(); return; }
          const frames = audioData.numberOfFrames;
          const numCh = audioData.numberOfChannels;
          const buf = ctx.createBuffer(numCh, frames, audioData.sampleRate);
          for (let c = 0; c < numCh; c++) {
            const data = buf.getChannelData(c);
            audioData.copyTo(data, { planeIndex: c, format: 'f32-planar' });
          }
          if (this.ctx === ctx) this._recordDecoded(buf);
          if (this.lastTimed) {
            const waiting = this._opusWaiting.shift();
            if (waiting) this._scheduleTimed(buf, waiting.timeline, waiting.rate);
          } else {
            this.schedule(buf);
          }
          audioData.close();
        },
        error: (err: DOMException) => {
          console.warn('RxPlayer: AudioDecoder error', err);
          if (this.decoder === decoder) this.decoder = null;
        },
      });
      this.decoder = decoder;
      this.decoder.configure({
        codec: 'opus',
        sampleRate: sr > 0 ? sr : SAMPLE_RATE,
        numberOfChannels: ch === 2 ? 2 : 1,
      });
    }

    if (!this.decoder || this.decoder.state === 'closed') {
      this.decoder = null;
      return;
    }

    if (timeline) {
      this._opusFed = timeline;
      this._opusWaiting.push({ timeline, rate: sr });
    }
    const chunk = new EncodedAudioChunk({
      type: 'key',
      timestamp: this.opusTs,
      data: payload,
    });
    this.opusTs += 20_000;
    this.decoder.decode(chunk);
  }

  // ── Scheduler ──

  private _recordDecoded(buffer: AudioBuffer): void {
    if (this.diagnosticEnabled) {
      try {
        this._recordDecodedObservation(buffer);
      } catch {
        // Diagnostics must never interrupt decoding or the playback schedule.
        this._decodedObservation = null;
        this._decodedObservedAt = null;
      }
    }
    if (buffer.length <= 0 || (buffer.numberOfChannels !== 1 && buffer.numberOfChannels !== 2)) return;
    let peak = 0;
    for (let c = 0; c < buffer.numberOfChannels; c++) {
      for (const sample of buffer.getChannelData(c)) {
        if (!Number.isFinite(sample)) return;
        peak = Math.max(peak, Math.abs(sample));
      }
    }
    this._playback.decodedFrames = Math.min(MAX_COUNTER, this._playback.decodedFrames + 1);
    this._playback.pcmPeak = Math.round(Math.min(1, peak) * 100);
  }

  private _recordDecodedObservation(buffer: AudioBuffer): void {
    this._decodedObservation = null;
    this._decodedObservedAt = null;
    if (!Number.isInteger(buffer.length) || buffer.length <= 0 || buffer.length > MAX_DIAGNOSTIC_FRAMES
      || (buffer.numberOfChannels !== 1 && buffer.numberOfChannels !== 2)) return;
    const channels: DecodedObservation['channels'] = [];
    for (let c = 0; c < buffer.numberOfChannels; c++) {
      const data = buffer.getChannelData(c);
      if (data.length !== buffer.length) return;
      let peak = 0;
      let squares = 0;
      for (const sample of data) {
        if (!Number.isFinite(sample)) return;
        peak = Math.max(peak, Math.abs(sample));
        squares += sample * sample;
      }
      const rms = Math.sqrt(squares / buffer.length);
      if (!Number.isFinite(rms) || !Number.isFinite(peak)) return;
      channels.push({ rms, peak });
    }
    this._decodedObservation = { channelCount: buffer.numberOfChannels, frameCount: buffer.length, channels };
    this._decodedObservedAt = performance.now();
  }

  /** Effective jitter bounds for the current schedule() call: the configured
   *  pair while visible, widened to the background constants while the page
   *  is hidden (MOR-3965). Read at schedule time — no cached visibility
   *  state — so a player created while already hidden behaves identically. */
  private _jitterBounds(): { floorSec: number; ceilingSec: number } {
    let floorSec = this._floorSec;
    let ceilingSec = this._ceilingSec;
    if (typeof document !== 'undefined' && document.hidden) {
      floorSec = Math.max(floorSec, BACKGROUND_FLOOR_SEC);
      ceilingSec = Math.max(ceilingSec, BACKGROUND_CEILING_SEC);
    }
    if (this._stallSec > 0) {
      ceilingSec = Math.max(ceilingSec, floorSec + this._stallSec + STALL_CEILING_MARGIN_SEC);
    }
    return { floorSec, ceilingSec };
  }

  /** Record a delivery stall: a gap on the audio clock since the previous
   *  frame of at least STALL_MIN_SEC (see the constant's comment). */
  private _observeDeliveryGap(now: number): void {
    const previous = this._lastScheduleAt;
    this._lastScheduleAt = now;
    if (previous === null) return;
    const gap = now - previous;
    if (gap >= STALL_MIN_SEC) this._stallSec = Math.max(this._stallSec, Math.min(gap, STALL_MAX_SEC));
  }

  private schedule(buf: AudioBuffer): void {
    if (!this.ctx || !this.preGain) return;
    const now = this.ctx.currentTime;
    this._observeDeliveryGap(now);
    const { floorSec, ceilingSec } = this._jitterBounds();
    if (this.nextPlayTime === 0 || this.nextPlayTime < now) {
      // Preserve a still-future schedule even when its remaining lead is
      // below the jitter floor: rebasing it would insert a silent gap.
      // Only an exhausted schedule is an underrun; start()/flush() prime
      // a new schedule with the configured floor.
      if (this.nextPlayTime > 0) this._underruns++;
      this.nextPlayTime = now + floorSec;
    }
    if (this.nextPlayTime > now + ceilingSec) {
      this._droppedFrames++;
      return;
    }

    this._startSource(buf, this.nextPlayTime);
  }

  private _startSource(buf: AudioBuffer, at: number): void {
    if (!this.ctx || !this.preGain) return;
    const src = this.ctx.createBufferSource();
    src.buffer = buf;
    src.connect(this.preGain);
    src.start(at);
    const entry: ScheduledSource = { src, start: at, duration: buf.duration };
    src.addEventListener('ended', () => {
      const idx = this._scheduledSrcs.indexOf(entry);
      if (idx >= 0) this._scheduledSrcs.splice(idx, 1);
    });
    this._scheduledSrcs.push(entry);
    this.nextPlayTime = at + buf.duration;
    this._playback.scheduledFrames = Math.min(MAX_COUNTER, this._playback.scheduledFrames + 1);
    if (this._renewalEngine && !this._renewalStarted) {
      // First scheduled chunk: LIVE audio is actually playing (MOR-6243).
      this._renewalStarted = true;
      this._armRenewal(WEBKITGTK_FIRST_RENEWAL_MS);
    }
  }

  /** Schedule audio at its position (MOR-6858): it plays at position + offset.
   *  A lost frame leaves exactly its own length of silence, and nothing plays
   *  twice or backwards. The offset changes only when a new source starts, when
   *  audio comes late and nothing else is left to play, when the context stood
   *  still, and when delay is left that nobody needs. Between frames
   *  `end + offset` is `nextPlayTime`, also after a skip or a trim. */
  private _scheduleTimed(buf: AudioBuffer, timeline: RxTimeline, rate: number): void {
    if (!this.ctx || !this.preGain) return;
    const now = this.ctx.currentTime;
    const previous = this._lastScheduleAt;
    this._observeDeliveryGap(now);
    const pause = previous === null ? 0 : now - previous;
    const position = timeline.start / rate;
    const transit = now - position;
    const earliest = now + this._jitterBounds().floorSec;
    const halfSample = 0.5 / rate;

    let path = this._timed;
    if (!path || path.incarnation !== timeline.incarnation || path.generation !== timeline.generation) {
      const at = Math.max(earliest, this.nextPlayTime);  // what is scheduled plays on
      path = {
        incarnation: timeline.incarnation, generation: timeline.generation,
        offset: at - position, end: position, received: position,
        leastTransit: transit, previousTransit: transit, transitMedia: 0, lateSince: null,
        spareFrom: now + TIMED_BURST_SEC, spareLead: Infinity, stallUntil: 0,
      };
      this._timed = path;
    }
    if (pause >= TIMED_OUTAGE_SEC) path.lateSince = null;
    path.received = Math.max(path.received, position + buf.duration);
    if (position < path.end - halfSample) {
      this._droppedFrames++;
      return;
    }
    if (pause >= STALL_MIN_SEC) path.stallUntil = now + TIMED_STALL_MEMORY_SEC;

    const hidden = typeof document !== 'undefined' && document.hidden;
    const unfocused = typeof document !== 'undefined' && !document.hasFocus();
    const limit = hidden ? BACKGROUND_CEILING_SEC : unfocused ? STALL_MAX_SEC : TIMED_LATE_LIMIT_SEC;
    const lead = position + path.offset - now;
    if (lead < 0) {
      const age = transit - Math.min(path.leastTransit, path.previousTransit);
      if (age > limit) {
        path.lateSince ??= now;
        if (now - path.lateSince < TIMED_SLOWER_PATH_SEC) {
          this._droppedFrames++;
          return;
        }
        path.leastTransit = path.previousTransit = transit;
      }
      this._underruns++;
      this._moveTimed(path, earliest - position, now);
    } else if (lead > limit + TIMED_AHEAD_MARGIN_SEC) {
      if (this.nextPlayTime > now) {
        this._droppedFrames++;
        return;
      }
      // The context stood still while the audio went on.
      path.leastTransit = path.previousTransit = transit;
      this._moveTimed(path, earliest - position, now);
    }
    path.lateSince = null;

    const when = position + path.offset;
    const joins = Math.abs(when - this.nextPlayTime) <= halfSample;
    this._startSource(buf, joins ? this.nextPlayTime : when);
    path.end = position + buf.duration;

    path.leastTransit = Math.min(path.leastTransit, transit);
    path.transitMedia += buf.duration;
    if (path.transitMedia >= TIMED_TRANSIT_SEC) {
      path.previousTransit = path.leastTransit;
      path.leastTransit = transit;
      path.transitMedia = 0;
    }
    if (hidden) {
      path.spareFrom = now;
      path.spareLead = Infinity;
      return;
    }
    const keep = this._floorSec + (unfocused && now < path.stallUntil ? this._stallSec : 0);
    this._skipSpareDelay(path, when - now - keep, buf.duration, now);
  }

  private _moveTimed(path: TimedPath, offset: number, now: number): void {
    path.offset = offset;
    path.spareFrom = now + TIMED_BURST_SEC;
    path.spareLead = Infinity;
  }

  /** The next whole frames of the spare delay are not played: they lie before
   *  `end` now, and the frame after them joins what is scheduled. */
  private _skipSpareDelay(path: TimedPath, spare: number, frame: number, now: number): void {
    if (now < path.spareFrom) return;
    path.spareLead = Math.min(path.spareLead, spare);
    if (now - path.spareFrom < TIMED_SPARE_WINDOW_SEC) return;
    const skip = path.spareLead > TIMED_SPARE_SEC ? Math.floor(path.spareLead / frame) * frame : 0;
    path.end += skip;
    path.offset -= skip;
    path.spareFrom = now;
    path.spareLead = Infinity;
  }

  /** Stop not-yet-started sources beyond the foreground jitter ceiling and
   *  pull nextPlayTime back to the kept tail (MOR-3965): returning to the
   *  foreground must not leave seconds of delayed audio queued. */
  private _trimToForegroundBounds(): void {
    this._trimToBounds(this._ceilingSec);
  }

  /** Stop not-yet-started sources ending beyond `limitSec` past now and
   *  pull nextPlayTime back to the kept tail. Whole buffers only — a source
   *  that already started keeps playing, so there is no click. Trimmed
   *  frames count as dropped: they were scheduled and are audibly skipped,
   *  so the audio_stats uplink must see them. */
  private _trimToBounds(limitSec: number): void {
    if (!this.ctx || this._scheduledSrcs.length === 0) return;
    const now = this.ctx.currentTime;
    const limit = now + limitSec;
    let stopped = 0;
    let tailEnd = 0;
    const kept: ScheduledSource[] = [];
    for (const entry of this._scheduledSrcs) {
      if (entry.start <= now || entry.start + entry.duration <= limit) {
        kept.push(entry);
        tailEnd = entry.start + entry.duration;
      } else {
        try { entry.src.stop(); } catch { /* already ended */ }
        stopped++;
      }
    }
    this._scheduledSrcs = kept;
    if (stopped === 0) return;
    this._droppedFrames += stopped;
    // Re-anchor at the kept tail (or the floor when nothing playable
    // remains) so the next frame continues the timeline without a
    // spurious underrun and within the foreground ceiling.
    this.nextPlayTime = Math.max(tailEnd, now + this._floorSec);
    if (this._timed) {
      // The next audio joins here, also when a skip was still going on.
      this._timed.end = this._timed.received;
      this._timed.offset = this.nextPlayTime - this._timed.received;
    }
  }

  private _applyGraphState(): void {
    if (!this.mainGain || !this.subGain || !this.mainPanner || !this.subPanner) {
      return; // graph not built yet (start() hasn't run); state cached
    }
    const mainOn = this._focus === 'main' || this._focus === 'both';
    const subOn = this._focus === 'sub' || this._focus === 'both';
    const centre = this._splitStereo ? 1 : CENTRE_PAN_COMPENSATION;
    this.mainGain.gain.value = mainOn ? dbToLinear(this._mainGainDb) * centre : 0;
    this.subGain.gain.value = subOn ? dbToLinear(this._subGainDb) * centre : 0;
    this.mainPanner.pan.value = this._splitStereo ? -1 : 0;
    this.subPanner.pan.value = this._splitStereo ? +1 : 0;
  }
}

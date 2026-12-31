/**
 * TX Microphone — captures mic, encodes Opus when available, otherwise sends PCM16.
 *
 * WebCodecs is not consistently available in embedded WebViews, so the PCM16
 * path keeps Tauri packaged builds usable while the backend handles the radio
 * contract.
 */

import {
  buildTxHeader, TX_BITRATE, SAMPLE_RATE, TX_PCM_SAMPLE_RATES, CHANNELS, CODEC_PCM16,
} from './constants';
import { getTxMicProcessing } from '../stores/tx-mic-processing.svelte';
import { getTxInputDevice } from '../stores/tx-input-device.svelte';

export type TxSendFn = (data: ArrayBuffer) => void;
type LegacyGetUserMedia = (
  constraints: MediaStreamConstraints,
  success: (stream: MediaStream) => void,
  failure: (error: DOMException | Error) => void,
) => void;

type NavigatorWithLegacyMedia = Navigator & {
  getUserMedia?: LegacyGetUserMedia;
  webkitGetUserMedia?: LegacyGetUserMedia;
  mozGetUserMedia?: LegacyGetUserMedia;
};

export type TxCodec = 'opus' | 'pcm16';

/**
 * Stable classification of a TX microphone capture failure (MOR-4602).
 * Codes drive the operator toast; the English `reason` is display-only and
 * is never matched on. `device-substituted` (MOR-5701) is a stream the
 * browser opened on another microphone than the chosen one.
 */
export type TxCaptureFailureCode =
  | 'cancelled' | 'permission' | 'insecure-context' | 'unsupported'
  | 'capture' | 'device-missing' | 'device-substituted' | 'device-lost' | 'encoder'
  | 'sample-rate';

export interface TxCaptureFailure {
  /** Machine-readable classification; maps to the toast reason code. */
  code: TxCaptureFailureCode;
  /** DOMException name or pipeline stage, for diagnostics. */
  category: string;
  /** English cause, shown as a toast parameter; never matched on. */
  reason: string;
  /** Date.now() at the moment of failure. */
  at: number;
}

/**
 * Facts of the input a TX capture opened (MOR-5829), reported to the server
 * when TX capture starts so a transmission that ends with no frame can name
 * the device. Field names are the wire names of the server's `TxInputFacts`
 * (src/rigplane/diagnostics/contributor.py); `null` = not reported.
 */
export interface TxInputFacts {
  label: string;
  device_id: string | null;
  sample_rate: number | null;
  channels: number | null;
  context_state: string | null;
}

function positive(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null;
}

/** How long the Opus conversion context may take to reach `running` (MOR-4594). */
const CONTEXT_RUNNING_DEADLINE_MS = 500;

const CAPTURE_ERROR_NAMES = new Set([
  'NotAllowedError', 'NotFoundError', 'NotReadableError', 'OverconstrainedError',
  'AbortError', 'SecurityError', 'InvalidStateError', 'TypeError',
]);

/**
 * Refusals that mean the device an `exact` id named is not there (MOR-5701).
 * Chrome answers `OverconstrainedError`, Firefox `NotFoundError`. A refused
 * permission or a busy device is something else and is reported as before.
 */
const SAVED_DEVICE_NOT_FOUND = new Set(['OverconstrainedError', 'NotFoundError']);

/** Said to the console when a stream is refused for coming from another microphone (MOR-5701). */
const SUBSTITUTED_DEVICE_LOG =
  '[TxMic] the browser opened another microphone than the TX input device chosen; capture not started';

/**
 * The device a stream's audio track says it captures (MOR-5701); null when
 * the engine reports none, so there is nothing to compare.
 */
function reportedDeviceId(stream: MediaStream): string | null {
  const track = stream.getAudioTracks()[0];
  if (!track) return null;
  try {
    const deviceId = track.getSettings?.().deviceId;
    return typeof deviceId === 'string' && deviceId !== '' ? deviceId : null;
  } catch {
    return null;
  }
}

/** DOMException name of a getUserMedia refusal; `unknown` when it names none. */
function refusalCategory(error: unknown): string {
  const name = typeof error === 'object' && error !== null && 'name' in error ? error.name : undefined;
  return typeof name === 'string' && CAPTURE_ERROR_NAMES.has(name) ? name : 'unknown';
}

/**
 * What the capture asks of the microphone. `processing` is the operator's
 * TX mic processing mode (MOR-4596). `inputDeviceId` is the saved TX input
 * device (MOR-5701): `ideal` would let the browser hand over another
 * microphone without a word, so only `exact` makes a missing device a
 * refusal the capture can answer.
 */
function captureConstraints(processing: boolean, inputDeviceId?: string): MediaTrackConstraints {
  // The default is raw (MOR-4312): the browser's voice-call processing is
  // wrong for a radio transmitter — noise suppression gates and darkens
  // speech, automatic gain control pumps and distorts it, and on Android
  // echo cancellation also moves the capture to the band-limited call
  // route; the radio's own speech processing shapes the audio. Echo
  // cancellation has nothing to cancel: the receive audio is silent while
  // the radio transmits. Operators who need the processing choose
  // `browser`, which turns all three on.
  return {
    channelCount: CHANNELS,
    sampleRate: SAMPLE_RATE,
    echoCancellation: processing,
    noiseSuppression: processing,
    autoGainControl: processing,
    ...(inputDeviceId === undefined ? {} : { deviceId: { exact: inputDeviceId } }),
  };
}

/** Outcome of adopting a server-advertised TX codec. */
export interface TxCodecSwitch {
  /** True when a live capture was actually moved onto PCM16. */
  switched: boolean;
  /**
   * Non-null when the PCM16 leg refused to start. The capture is left
   * untouched and still running on Opus — which the server cannot decode —
   * so the caller must end the TX session rather than report a working
   * fallback.
   */
  error: TxCaptureFailure | null;
}

export class TxMic {
  private stream: MediaStream | null = null;
  private encoder: AudioEncoder | null = null;
  private reader: ReadableStreamDefaultReader<AudioData> | null = null;
  private audioContext: AudioContext | null = null;
  // Context that converts whatever the device delivers to SAMPLE_RATE mono for
  // the Opus encoder (MOR-4594). Separate from `audioContext`: the PCM16 leg
  // is brought up before this one is torn down on a codec switch.
  private opusContext: AudioContext | null = null;
  private pcmSource: MediaStreamAudioSourceNode | null = null;
  private pcmProcessor: ScriptProcessorNode | null = null;
  private resampler = new TxPcmResampler();
  private seq = 0;
  private _active = false;
  private sendFn: TxSendFn;
  // Capture-local identity also cancels getUserMedia that settles after stop().
  private captureGeneration = 0;
  private _lastCaptureFailure: TxCaptureFailure | null = null;

  /** Existing capture identity, for rejecting stale asynchronous outcomes. */
  get captureEpoch(): number { return this.captureGeneration; }

  /** Safe last acquisition failure; retained across stop/retry for diagnostics. */
  get lastCaptureFailure(): TxCaptureFailure | null {
    return this._lastCaptureFailure;
  }

  /** Failure category of the last acquisition failure (diagnostic uplink). */
  get lastCaptureFailureCategory(): string | null {
    return this._lastCaptureFailure?.category ?? null;
  }

  /**
   * Facts of the open input for the `audio_tx_input` uplink (MOR-5829);
   * null when no capture is open. `sample_rate` and `channels` are what the
   * device delivers per `getSettings()` (the constraints are only hints),
   * with the conversion context's rate when the engine reports none.
   * `context_state` is the state of each AudioContext of the capture graph
   * — the PCM16 capture context, then the Opus conversion context — as read
   * at that moment; `none` when the raw track feeds the encoder directly.
   * With a saved TX input device (MOR-5701) this is that device; after the
   * fallback that follows a missing one, the default microphone.
   */
  get inputFacts(): TxInputFacts | null {
    const track = this.stream?.getAudioTracks()[0];
    if (!this._active || !track) return null;
    let settings: MediaTrackSettings = {};
    try {
      settings = track.getSettings?.() ?? {};
    } catch {
      // An engine without getSettings reports no device facts.
    }
    const states = [this.audioContext, this.opusContext]
      .map((context) => context?.state)
      .filter((state): state is AudioContextState => typeof state === 'string');
    const contextRate = this.audioContext?.sampleRate ?? this.opusContext?.sampleRate;
    return {
      label: typeof track.label === 'string' ? track.label : '',
      device_id: typeof settings.deviceId === 'string' ? settings.deviceId : null,
      sample_rate: positive(settings.sampleRate) ?? positive(contextRate),
      channels: positive(settings.channelCount),
      context_state: states.length > 0 ? states.join('/') : 'none',
    };
  }
  private removeTrackEnded: (() => void) | null = null;
  // Sticky: the server told us it cannot decode Opus (MOR-1791). Kept across
  // start/stop so every later PTT opens on PCM16 from the very first frame.
  private pcm16Pinned = false;
  // Rate the PCM16 leg must deliver, named by the audio_tx_format ack
  // (MOR-1794). Capture itself stays at SAMPLE_RATE; only the emitted frames
  // move. Defaults to SAMPLE_RATE, so a server that never names a rate — and
  // the bench radios that negotiate 48 kHz — keep today's behaviour.
  private pcm16Rate = SAMPLE_RATE;

  /**
   * `onCaptureDied` receives a failure that ends a running capture.
   * `onInputDeviceFallback` runs when a capture opens on the default
   * microphone because the saved TX input device was not there (MOR-5701):
   * the transmission works, and the operator still gets to know.
   */
  constructor(
    sendFn: TxSendFn,
    private readonly onCaptureDied?: (failure: TxCaptureFailure) => void,
    private readonly onInputDeviceFallback?: () => void,
  ) {
    this.sendFn = sendFn;
  }

  get active(): boolean {
    return this._active;
  }

  /** Codec currently being emitted, or null when not capturing. */
  get codec(): TxCodec | null {
    if (!this._active) return null;
    return this.encoder !== null ? 'opus' : 'pcm16';
  }

  private makeFailure(code: TxCaptureFailureCode, category: string, reason: string): TxCaptureFailure {
    return { code, category, reason, at: Date.now() };
  }

  /** Record a start() failure and return it; the caller tears down. */
  private failStart(code: TxCaptureFailureCode, category: string, reason: string): TxCaptureFailure {
    const failure = this.makeFailure(code, category, reason);
    this._lastCaptureFailure = failure;
    return failure;
  }

  /** Classify a refused getUserMedia (MOR-4602), record it and return it; the caller tears down. */
  private failOpen(category: string): TxCaptureFailure {
    const failure = category === 'NotAllowedError'
      ? this.makeFailure('permission', category, 'permission denied')
      : category === 'NotFoundError'
        ? this.makeFailure('device-missing', category, 'no microphone found')
        : this.makeFailure('capture', category, `capture failed (${category})`);
    this._lastCaptureFailure = failure;
    console.warn(`[TxMic] getUserMedia rejected: ${category}`);
    return failure;
  }

  /**
   * Adopt the codec the server says it can accept (MOR-1791).
   *
   * The server cannot decode Opus on hosts without a native opus codec; it
   * knows this at TX start and now says so. Rather than key the radio while
   * every Opus frame is dropped fail-closed, switch to the PCM16 capture
   * path that already exists below — same path, same MediaStream, no second
   * permission prompt, no new transport.
   *
   * `'opus'` never tears down a running capture: when the decoder is
   * available the client keeps its own codec choice, exactly as before this
   * negotiation existed. The named rate is still remembered, because a
   * browser without main-thread `MediaStreamTrackProcessor` (Firefox,
   * Safari) captures through the PCM16 leg even on an `opus` answer, and
   * that leg must emit at the radio's rate, not at the capture rate.
   *
   * `sampleRate` is the rate the ack says the radio will play the PCM16 at.
   * It is remembered for both codec answers, even when no capture is
   * running, so the next PTT emits at it from the first frame — and a
   * running PCM16 leg picks it up on the next callback, since
   * `queuePcmSamples` reads it live. A rate the contract does not admit is
   * refused here, before any frame leaves: silent wrong-rate delivery is the
   * one outcome that must stay impossible (MOR-1794).
   *
   * PCM16 is brought up BEFORE the Opus leg is torn down. A refusal must
   * never kill capture out from under a keyed transmitter, so on failure the
   * running Opus capture is left whole and the error is returned for the
   * caller to act on — it is never swallowed.
   */
  applyServerCodec(codec: TxCodec, sampleRate: number = SAMPLE_RATE): TxCodecSwitch {
    if (!(TX_PCM_SAMPLE_RATES as readonly number[]).includes(sampleRate)) {
      const admitted = TX_PCM_SAMPLE_RATES.join(', ');
      return {
        switched: false,
        error: {
          code: 'sample-rate',
          category: 'negotiated-rate',
          reason: `negotiated sample rate ${sampleRate} Hz is not supported (expected one of ${admitted})`,
          at: Date.now(),
        },
      };
    }
    // The radio's rate, whatever the codec answer: the Opus encoder path is
    // untouched by it, but any use of the PCM16 leg resamples to it.
    this.pcm16Rate = sampleRate;
    if (codec === 'opus') {
      this.pcm16Pinned = false;
      return { switched: false, error: null };
    }
    this.pcm16Pinned = true;
    if (!this._active || this.encoder === null) return { switched: false, error: null };

    const error = this.startPcmFallback({ abortCapture: false });
    if (error !== null) return { switched: false, error };
    this.stopOpusCapture();
    return { switched: true, error: null };
  }

  /** Check if browser supports TX mic */
  static supported(): boolean {
    return TxMic.getUserMedia() !== null && (TxMic.supportsWebCodecs() || TxMic.supportsPcmCapture());
  }

  private static supportsWebCodecs(): boolean {
    return (
      typeof AudioEncoder !== 'undefined' &&
      typeof MediaStreamTrackProcessor !== 'undefined'
    );
  }

  private static supportsPcmCapture(): boolean {
    const audioContextCtor = TxMic.audioContextCtor();
    return TxMic.getUserMedia() !== null && audioContextCtor !== null;
  }

  private static audioContextCtor(): typeof AudioContext | null {
    const globals = globalThis as typeof globalThis & {
      webkitAudioContext?: typeof AudioContext;
    };
    return globals.AudioContext ?? globals.webkitAudioContext ?? null;
  }

  private static getUserMedia(): ((constraints: MediaStreamConstraints) => Promise<MediaStream>) | null {
    if (typeof navigator === 'undefined') return null;

    if (navigator.mediaDevices?.getUserMedia) {
      return navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    }

    const legacyNavigator = navigator as NavigatorWithLegacyMedia;
    const legacy =
      legacyNavigator.getUserMedia ??
      legacyNavigator.webkitGetUserMedia ??
      legacyNavigator.mozGetUserMedia;
    if (!legacy) return null;

    return (constraints: MediaStreamConstraints) =>
      new Promise((resolve, reject) => {
        legacy.call(legacyNavigator, constraints, resolve, reject);
      });
  }

  async start(): Promise<TxCaptureFailure | null> {
    if (this._active) return null;

    // Plain HTTP (non-localhost) hides getUserMedia entirely, so check the
    // connection before blaming the browser (MOR-2845): the operator can act
    // on "open the --tls address", not on "get another browser".
    if (typeof window !== 'undefined' && window.isSecureContext === false) {
      return this.failStart('insecure-context', 'insecure-context', 'insecure context');
    }

    const getUserMedia = TxMic.getUserMedia();
    if (!getUserMedia || !TxMic.supported()) {
      return this.failStart('unsupported', 'capture-unsupported', 'microphone capture not supported');
    }

    const generation = ++this.captureGeneration;
    const processing = getTxMicProcessing() === 'browser';
    const constraints = captureConstraints(processing);
    // MOR-5701: the TX input device the operator chose, if any. Without a
    // choice this is exactly the call made before the picker existed.
    const chosen = getTxInputDevice();
    let stream: MediaStream;
    let onDefaultDevice = false;
    try {
      stream = await getUserMedia({
        audio: chosen === null ? constraints : captureConstraints(processing, chosen.deviceId),
      });
    } catch (error: unknown) {
      if (generation !== this.captureGeneration) {
        // A rejection settling after stop() is that cancellation itself, not
        // a genuine refusal (MOR-3753): no category, no failure reason.
        return this.makeFailure('cancelled', 'cancelled', 'capture start cancelled');
      }
      const category = refusalCategory(error);
      if (chosen === null || !SAVED_DEVICE_NOT_FOUND.has(category)) {
        return this.failOpen(category);
      }
      // MOR-5701: the saved device is not there — unplugged, or the browser
      // issued new ids after the microphone permission was granted afresh.
      // The default microphone carries the transmission and the operator is
      // told; the choice is kept for when the device is back.
      console.warn(`[TxMic] saved TX input device not found (${category}); opening the default device`);
      onDefaultDevice = true;
      try {
        stream = await getUserMedia({ audio: constraints });
      } catch (fallbackError: unknown) {
        if (generation !== this.captureGeneration) {
          return this.makeFailure('cancelled', 'cancelled', 'capture start cancelled');
        }
        return this.failOpen(refusalCategory(fallbackError));
      }
    }

    if (generation !== this.captureGeneration) {
      stream.getTracks().forEach(track => track.stop());
      return this.makeFailure('cancelled', 'cancelled', 'capture start cancelled');
    }
    // MOR-5701: `exact` asks for that device or a refusal, and Safari 26.3
    // with a USB interface answers with the built-in microphone instead. A
    // stream that is not the chosen device is closed here, before anything
    // is adopted or TX is admitted: the operator chose what goes out, and is
    // told rather than handed a substitution. The category names the
    // constraint the browser violated — the refusal it owed — which is also
    // what the server's capture diagnostics keep. An engine that reports no
    // device id cannot be checked and opens as before. Only the stream opened
    // for the chosen device is compared: the default microphone that stands in
    // for a missing one was not asked for by id.
    const openedId = chosen === null || onDefaultDevice ? null : reportedDeviceId(stream);
    if (chosen !== null && openedId !== null && openedId !== chosen.deviceId) {
      stream.getTracks().forEach(track => track.stop());
      console.warn(SUBSTITUTED_DEVICE_LOG);
      return this.failStart(
        'device-substituted', 'OverconstrainedError',
        'the browser opened another microphone than the TX input device chosen',
      );
    }
    this.stream = stream;
    this._active = true;
    const track = stream.getAudioTracks()[0];
    const onEnded = () => this.failCapture(generation, 'device-lost', 'track-ended', 'microphone track ended');
    track.addEventListener('ended', onEnded);
    this.removeTrackEnded = () => track.removeEventListener('ended', onEnded);
    if (track.readyState === 'ended') {
      // The device vanished between grant and wiring: the same device-lost
      // classification as a mid-capture track end.
      const failure = this.makeFailure('device-lost', 'track-ended', 'microphone track ended');
      this._lastCaptureFailure = failure;
      this.stop();
      this.onCaptureDied?.(failure);
      return failure;
    }
    if (onDefaultDevice) this.onInputDeviceFallback?.();
    this.seq = 0;
    this.resampler.reset();

    if (this.pcm16Pinned || !TxMic.supportsWebCodecs()) {
      return this.startPcmFallback();
    }

    // getUserMedia constraints are hints: a device may deliver 44.1 kHz or
    // stereo, which the 48 kHz mono encoder rejects on its first frame. A
    // context at SAMPLE_RATE resamples; a one-channel explicit destination
    // downmixes (MOR-4594).
    const encoderTrack = this.openEncoderTrack(track, generation);

    let reader: ReadableStreamDefaultReader<AudioData>;
    let encoder: AudioEncoder;
    try {
      const processor = new MediaStreamTrackProcessor({ track: encoderTrack });
      reader = this.reader = processor.readable.getReader();

      let sentFrames = 0;
      encoder = this.encoder = new AudioEncoder({
        output: (chunk: EncodedAudioChunk) => {
          if (!this._active || this.encoder !== encoder || generation !== this.captureGeneration) return;
          const payload = new Uint8Array(chunk.byteLength);
          chunk.copyTo(payload);
          const header = buildTxHeader(this.seq++);
          const frame = new Uint8Array(header.length + payload.length);
          frame.set(header);
          frame.set(payload, header.length);
          this.sendFn(frame.buffer);
          sentFrames++;
          if (sentFrames <= 3 || sentFrames % 50 === 0) {
            console.log(`[TxMic] sent frame #${sentFrames}, size=${frame.length} bytes`);
          }
        },
        error: (err: DOMException) => {
          if (this.encoder === encoder) this.failCapture(generation, 'encoder', 'encoder-error', `encoder error: ${err.message}`);
        },
      });
    } catch (err) {
      // Never leave a started capture behind a failed start.
      const failure = this.makeFailure(
        'encoder', 'encoder-init', `encoder init failed: ${err instanceof Error ? err.message : String(err)}`,
      );
      this._lastCaptureFailure = failure;
      this.stop();
      return failure;
    }

    try {
      this.encoder.configure({
        codec: 'opus',
        sampleRate: SAMPLE_RATE,
        numberOfChannels: CHANNELS,
        bitrate: TX_BITRATE,
      });
    } catch (err) {
      // Never leave a started capture behind a failed start.
      const failure = this.makeFailure(
        'encoder', 'encoder-configure', `encoder configure failed: ${err instanceof Error ? err.message : String(err)}`,
      );
      this._lastCaptureFailure = failure;
      this.stop();
      return failure;
    }

    // Read loop
    void this.readLoop(reader, encoder, generation);
    return null;
  }

  stop(): void {
    this._active = false;
    ++this.captureGeneration;
    this.removeTrackEnded?.();
    this.removeTrackEnded = null;
    if (this.pcmProcessor) {
      this.pcmProcessor.disconnect();
      this.pcmProcessor.onaudioprocess = null;
      this.pcmProcessor = null;
    }
    if (this.pcmSource) {
      this.pcmSource.disconnect();
      this.pcmSource = null;
    }
    if (this.audioContext) {
      this.audioContext.close().catch(() => {});
      this.audioContext = null;
    }
    this.resampler.reset();
    this.stopOpusCapture();
    if (this.stream) {
      this.stream.getTracks().forEach(t => t.stop());
      this.stream = null;
    }
  }

  /** Tear down the WebCodecs encoder leg, leaving the MediaStream open. */
  private stopOpusCapture(): void {
    const reader = this.reader;
    const encoder = this.encoder;
    // Invalidate before cancellation/close can deliver their terminal callbacks.
    this.reader = null;
    this.encoder = null;
    reader?.cancel().catch(() => {});
    try { encoder?.close(); } catch { /* ok */ }
    this.opusContext?.close().catch(() => {});
    this.opusContext = null;
  }

  /**
   * Track at SAMPLE_RATE mono for the encoder, whatever the device delivers.
   * Without an AudioContext, or when it cannot run at SAMPLE_RATE, the raw
   * track is used as before.
   */
  private openEncoderTrack(track: MediaStreamTrack, generation: number): MediaStreamTrack {
    const audioContextCtor = TxMic.audioContextCtor();
    if (!audioContextCtor || !this.stream) return track;
    let context: AudioContext | null = null;
    try {
      context = new audioContextCtor({ sampleRate: SAMPLE_RATE });
      if (Math.round(context.sampleRate) !== SAMPLE_RATE) {
        // Cannot convert here; the raw track is no worse than before.
        context.close().catch(() => {});
        return track;
      }
      const destination = context.createMediaStreamDestination();
      destination.channelCount = CHANNELS;
      destination.channelCountMode = 'explicit';
      context.createMediaStreamSource(this.stream).connect(destination);
      const converted = destination.stream.getAudioTracks()[0];
      if (!converted) throw new Error('no converted track');
      this.opusContext = context;
      // A context that cannot start delivers no audio; end the capture rather
      // than admit TX on a stalled graph.
      // Only the live Opus context may end the capture: one retired by a
      // codec switch keeps the generation, so identity is checked too.
      const live = context;
      const fail = (category: string, reason: string) => {
        if (this.opusContext !== live) return;
        this.failCapture(generation, 'capture', category, reason);
      };
      live.resume?.().catch((err: unknown) => (
        fail('context-resume', `audio context resume failed: ${String(err)}`)
      ));
      // Without a user gesture (hardware PTT, RC-28, CAT) resume() may never
      // settle; a context still not running by the deadline is the same failure.
      setTimeout(() => {
        if (live.state !== 'running') {
          fail('context-not-running', `audio context not running (${live.state})`);
        }
      }, CONTEXT_RUNNING_DEADLINE_MS);
      return converted;
    } catch (err) {
      console.warn(`[TxMic] mic conversion unavailable, using raw track: ${String(err)}`);
      context?.close().catch(() => {});
      this.opusContext = null;
      return track;
    }
  }

  /**
   * Bring up the PCM16 capture leg.
   *
   * `abortCapture` is true when this IS the capture (called from `start()`),
   * so a refusal must tear the whole attempt down. It is false when swapping
   * a live Opus capture over (`applyServerCodec`), where the running capture
   * must survive a refusal rather than die under a keyed transmitter.
   */
  private startPcmFallback({ abortCapture = true } = {}): TxCaptureFailure | null {
    const audioContextCtor = TxMic.audioContextCtor();
    if (!audioContextCtor || !this.stream) {
      return this.failStart('unsupported', 'pcm-unsupported', 'PCM capture not supported');
    }

    let context: AudioContext;
    try {
      context = new audioContextCtor({ sampleRate: SAMPLE_RATE });
    } catch (err) {
      const failure = this.makeFailure(
        'capture', 'pcm-context-init', `audio context init failed: ${err instanceof Error ? err.message : String(err)}`,
      );
      this._lastCaptureFailure = failure;
      if (abortCapture) this.stop();
      return failure;
    }
    this.audioContext = context;
    const actualRate = context.sampleRate;
    if (Math.round(actualRate) !== SAMPLE_RATE) {
      // Read the rate BEFORE tearing down: both teardowns null out
      // `audioContext`, and reading it afterwards threw a TypeError instead
      // of returning this failure.
      const failure = this.makeFailure(
        'sample-rate', 'sample-rate', `unsupported mic sample rate ${actualRate} Hz`,
      );
      this._lastCaptureFailure = failure;
      if (abortCapture) {
        this.stop();
      } else {
        context.close().catch(() => {});
        this.audioContext = null;
      }
      return failure;
    }

    try {
      this.pcmSource = context.createMediaStreamSource(this.stream);
      const processor = this.pcmProcessor = context.createScriptProcessor(1024, CHANNELS, CHANNELS);
      this.pcmProcessor.onaudioprocess = (event: AudioProcessingEvent) => {
        if (!this._active || this.pcmProcessor !== processor) return;
        const input = event.inputBuffer.getChannelData(0);
        this.queuePcmSamples(input);
      };
      this.pcmSource.connect(this.pcmProcessor);
      this.pcmProcessor.connect(context.destination);
    } catch (err) {
      const failure = this.makeFailure(
        'capture', 'pcm-graph-init', `audio graph init failed: ${err instanceof Error ? err.message : String(err)}`,
      );
      this._lastCaptureFailure = failure;
      if (abortCapture) {
        this.stop();
      } else {
        context.close().catch(() => {});
        this.audioContext = null;
        this.pcmSource = null;
        this.pcmProcessor = null;
      }
      return failure;
    }
    return null;
  }

  private queuePcmSamples(input: Float32Array): void {
    const outRate = this.pcm16Rate;
    const frameSamples = Math.floor(outRate * 0.02);
    // Capture arrives at SAMPLE_RATE; the radio plays whatever the ack named.
    // The resampler carries its phase across capture callbacks, so a
    // constant tone keeps its pitch and chunk boundaries do not step.
    const frames = this.resampler.push(input, frameSamples, SAMPLE_RATE / outRate);
    for (const frame of frames) {
      const payload = new Uint8Array(frameSamples * 2);
      const view = new DataView(payload.buffer);
      for (let i = 0; i < frameSamples; i += 1) {
        const clamped = Math.max(-1, Math.min(1, frame[i] ?? 0));
        const pcm = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
        view.setInt16(i * 2, Math.round(pcm), true);
      }
      const header = buildTxHeader(this.seq++, CODEC_PCM16, outRate);
      const packet = new Uint8Array(header.length + payload.length);
      packet.set(header);
      packet.set(payload, header.length);
      this.sendFn(packet.buffer);
    }
  }

  private failCapture(generation: number, code: TxCaptureFailureCode, category: string, reason: string): void {
    if (!this._active || generation !== this.captureGeneration) return;
    const failure = this.makeFailure(code, category, reason);
    this._lastCaptureFailure = failure;
    this.stop();
    this.onCaptureDied?.(failure);
  }

  private async readLoop(
    reader: ReadableStreamDefaultReader<AudioData>, encoder: AudioEncoder, generation: number,
  ): Promise<void> {
    const current = () => this._active && this.reader === reader && generation === this.captureGeneration;
    while (current()) {
      let result: ReadableStreamReadResult<AudioData>;
      try {
        result = await reader.read();
      } catch (err) {
        if (current()) this.failCapture(generation, 'capture', 'reader-failed', `capture reader failed: ${String(err)}`);
        break;
      }
      if (result.done) {
        if (current()) this.failCapture(generation, 'capture', 'reader-ended', 'capture reader ended');
        break;
      }
      try {
        if (current()) encoder.encode(result.value);
      } catch (err) {
        if (current()) this.failCapture(generation, 'encoder', 'encoder-encode', `encoder failed: ${String(err)}`);
      } finally {
        result.value.close();
      }
    }
  }
}

/**
 * Streaming linear resampler for the PCM16 leg (MOR-5849).
 *
 * Searched frontend/ for an existing resampler before adding the original
 * per-frame version: the only interpolation in the tree maps an S-meter
 * scale, and the server-side resample helpers operate on bytes after the
 * frame has already left. Neither can run on the capture callback, so the
 * PCM16 leg does the minimum here.
 *
 * The per-frame version mapped each chunk endpoint-to-endpoint, so when
 * the capture rate differed from the target rate the time base jumped at
 * every chunk. This one keeps the fractional read position across `push`
 * calls: output sample `m` always reads input time `tNext + m * step`,
 * whatever the chunking, so concatenated frames match one whole-signal
 * resample. `step` is input samples per output sample; `reset` starts a
 * new capture.
 */
export class TxPcmResampler {
  private carried: number[] = [];
  private tNext = 0;
  private base = 0;

  reset(): void {
    this.carried = [];
    this.tNext = 0;
    this.base = 0;
  }

  push(input: ArrayLike<number>, outLength: number, step: number): Float32Array[] {
    for (let i = 0; i < input.length; i += 1) {
      this.carried.push(input[i] ?? 0);
    }
    const frames: Float32Array[] = [];
    let t = this.tNext;
    for (;;) {
      // A fractional read position needs both neighbours: emitting before
      // the right one arrives clamps it to the left one, and whether it has
      // arrived depends on how the input was split. An integer position
      // needs only its own sample.
      const lastNeed = Math.ceil(t + (outLength - 1) * step);
      if (lastNeed >= this.base + this.carried.length) break;
      const frame = new Float32Array(outLength);
      for (let m = 0; m < outLength; m += 1) {
        const position = t + m * step - this.base;
        const index = Math.floor(position);
        const fraction = position - index;
        const left = this.carried[index] ?? 0;
        const right = this.carried[index + 1] ?? left;
        frame[m] = left + (right - left) * fraction;
      }
      frames.push(frame);
      t += outLength * step;
      const drop = Math.floor(t) - this.base;
      if (drop > 0) {
        // splice removes at most what is buffered; advance only by that, so
        // a frame reaching past buffered input never moves `base` beyond the
        // samples actually removed.
        const removed = Math.min(drop, this.carried.length);
        this.carried.splice(0, removed);
        this.base += removed;
      }
    }
    this.tNext = t;
    return frames;
  }
}

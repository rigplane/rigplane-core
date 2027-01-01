/**
 * Audio Manager — manages the /api/v1/audio WebSocket, RX playback, TX mic.
 *
 * Usage:
 *   audioManager.startRx()  → opens WS, starts playback
 *   audioManager.stopRx()   → stops playback
 *   audioManager.startTx()  → captures mic, starts encoding
 *   audioManager.stopTx()   → stops mic
 */

import { RxPlayer, type RxAudioFocus, type RxPlaybackDiagnostics } from './rx-player';
import { TxMic, type TxCaptureFailure, type TxCaptureFailureCode, type TxCodec, type TxInputFacts } from './tx-mic';
import { CODEC_OPUS, CODEC_PCM16, parseRxHeader, SAMPLE_RATE, TX_PCM_SAMPLE_RATES } from './constants';
import {
  bindRxNoiseSuppression, DEFAULT_RX_NOISE_SUPPRESSION_SETTINGS, noiseSuppressionPercent,
  RX_NOISE_SUPPRESSION_STORAGE_KEY, RX_NOISE_SUPPRESSION_SETTINGS_STORAGE_KEY,
  RX_NOISE_SUPPRESSION_SETTINGS_TAG, RX_NOISE_SUPPRESSION_TAG,
  type RxNoiseSuppressionAck, type RxNoiseSuppressionSettings, type RxNoiseSuppressionState,
} from './rx-noise-suppression';
import { setAudioConnected } from '../stores/connection.svelte';
import { setRxAudioStreaming } from '../stores/rx-silence.svelte';
import { setRxEnabled, setTxEnabled, setTxCodecFallback, setRxError, setRxAttemptFailed, setTxError } from '../stores/audio.svelte';
import { ControllerClientError, type RecoveryOutcome, type RecoveryStop, RECOVERY_STOP_REASON } from '../transport/controller-client';
import { authenticatedWsUrl } from '../transport/ws-url';
import type { ControllerRole } from '../transport/message-transport';
import type { MessageTransport } from '../transport/message-transport';
import { canReconnectChannel, currentBundle } from '../transport/transport-bundle';
import { getCapabilities, subscribeCapabilities } from '$lib/stores/capabilities.svelte';
import { apiFetch } from '$lib/api/api-fetch';
import type { InfoResponse } from '$lib/types/protocol';

export type AudioFocus = RxAudioFocus;

/** The periodic ``audio_stats`` uplink payload (MOR-585, ADR §3.6), sent
 *  while RX is active. Consumed server-side by
 *  ``src/rigplane/web/handlers/audio.py:_bounded_audio_stats`` — an
 *  allowlist parser that tolerates absent/unknown fields, so every field
 *  here is optional on the wire from the receiver's perspective.
 *  ``rxSilentWhileFed`` (MOR-4740) flags "frames arrive, playback silent":
 *  receivedFrames grew between two consecutive intervals while
 *  scheduledFrames stayed flat. */
export interface AudioStatsUplink {
  type: 'audio_stats';
  underruns: number;
  buffer_depth_ms: number;
  dropped_frames: number;
  playback: RxPlaybackDiagnostics;
  microphoneCaptureError: string | null;
  rxSilentWhileFed: boolean;
}

/** The ``audio_tx_input`` uplink payload (MOR-5829): the facts of the input
 *  the TX capture opened, sent once right after ``audio_start direction=tx``
 *  and again after a reconnect, whose server channel starts knowing nothing.
 *  Mirrored server-side by ``TxInputFacts``
 *  (src/rigplane/diagnostics/contributor.py) and ``parse_tx_input_facts``
 *  (src/rigplane/web/handlers/audio.py), which bounds every field and
 *  ignores unknown ones. */
export interface AudioTxInputUplink extends TxInputFacts {
  type: 'audio_tx_input';
}

export interface AudioRoutingConfig {
  focus: AudioFocus;
  split_stereo: boolean;
  main_gain_db: number;
  sub_gain_db: number;
}

const BACKOFF_MIN = 500;
const BACKOFF_MAX = 10000;
// Link-quality uplink rate (MOR-585, ADR §3.6): low — one audio_stats
// message per 1.5 s while RX is active.
const AUDIO_STATS_INTERVAL_MS = 1500;

// Exact wire/reason strings from src/rigplane/web/handlers/audio.py
// (_send_error), mapped to toast codes. Mid-capture browser failures carry a
// typed TxCaptureFailure instead (MOR-4602) and map through
// TX_FAILURE_TOAST_CODES; a string reason here is a server refusal path and
// keeps the generic txAudioStopped behaviour.
const SERVER_TX_REFUSAL = 'audio_start: TX audio unavailable';
// MOR-6241: the station computer lists no playback device for the radio, so
// the server refused the transmit start alone; receive on the same socket
// goes on.
const SERVER_TX_DEVICE_REFUSAL_PREFIX = 'audio_start: TX audio failed to start:';
// Close reason of a remote client's local proxy: its control grant was
// suspended (and the radio released) since this transmit stream started.
// Mirrors AUDIO_TX_SUSPENDED_CLOSE_REASON in rigplane-pro proxy/server.py.
const TX_SUSPENDED_CLOSE_REASON = 'controller_grant_suspended';
const SERVER_RX_REFUSAL_PREFIX = 'audio_start: RX audio failed to start:';
// The publishable RX-start failure categories (src/rigplane/audio/
// usb_driver.py: audio_start_failure_reason) that mean the radio's USB
// audio devices could not be paired automatically. The refusal frame
// carries the category in `reason` (MOR-3823) and never exception text.
const SERVER_RX_DEVICE_REASONS = new Set([
  'usb_ambiguous',
  'usb_topology_names',
  'usb_topology_unavailable',
]);
// MOR-4030 case C: another program holds the radio's codec exclusively, so
// neither the exclusive open nor the shared fallback could start RX.
const SERVER_RX_DEVICE_IN_USE = 'device_in_use';

/** MOR-6256: on Linux the radio's sound card is held by another program or
 *  the computer's sound system, so the OS never listed it — the in-use
 *  category with the `card_held_not_listed` detail reason, told apart from
 *  "device not found". The frame carries the detail reason additively; an
 *  unknown or missing one keeps the generic in-use text. */
const RX_AUDIO_CARD_HELD: RxFailureAdvice = {
  text: 'The radio\'s sound card is in use by another program. On the computer the radio is connected to, close programs that use sound: WSJT-X, browser tabs, the volume control window. If that does not help, turn this card off in the sound settings and try again.',
  code: 'rxAudioCardHeld',
};

/** One RX-start refusal's operator advice: the English fallback text and the
 *  toast code that resolves the localized sentence (`core.toast.<code>`). */
interface RxFailureAdvice {
  readonly text: string;
  readonly code: string;
}

const STATION_DEVICE_NEEDED: RxFailureAdvice = {
  text: 'The radio\'s audio devices could not be paired automatically. The station\'s audio device has to be chosen on the station computer — whoever runs the station can do it in its audio device settings.',
  code: 'rxAudioStationDeviceNeeded',
};

/** MOR-6241: the station computer lists no playback device for the radio, so
 *  the transmit start was refused; receive is not affected. The English
 *  fallback text and the toast code (`core.toast.txAudioStationDeviceMissing`). */
const TX_STATION_DEVICE_MISSING: RxFailureAdvice = {
  text: 'The radio\'s transmit sound device was not found on the station computer. Close programs that use the radio\'s sound card, or choose the device in the audio settings there, then try again.',
  code: 'txAudioStationDeviceMissing',
};

// MOR-5389: the publishable RX-start failure categories whose advice is one
// plain sentence. `device_access_denied` (P22): Windows refused the open with
// E_ACCESSDENIED — another program holds the endpoint, or the microphone
// privacy toggle blocks it.
const SERVER_RX_FAILURE_ADVICE: ReadonlyMap<string, RxFailureAdvice> = new Map([
  ['device_access_denied', {
    text: 'Another program is using the radio\'s audio device, or Windows privacy settings block access to it. Close the other program or allow microphone access, then reconnect.',
    code: 'rxAudioAccessDenied',
  }],
  ['open_timeout', {
    text: 'The radio\'s audio device did not answer in time. Unplug the USB cable and plug it back in, or restart the radio, then turn the audio on again.',
    code: 'rxAudioOpenTimeout',
  }],
  ['format', {
    text: 'The radio\'s audio device does not accept the audio format RigPlane asked for. Choose another audio device or sample rate for the radio, then turn the audio on again.',
    code: 'rxAudioFormatUnsupported',
  }],
  ['radio_not_connected', {
    text: 'The radio is not answering, so its audio could not start. Check that the radio is on and its cable is connected, then turn the audio on again.',
    code: 'rxAudioRadioNotConnected',
  }],
]);

// MOR-5389: an `other` refusal says only that Core has no category for the
// failure; the reason behind it is the retained record's `detail.reason`
// (src/rigplane/audio/usb_driver.py: classify_audio_start_failure), which
// tells these reasons apart for the operator. Any other reason, or none,
// gets the support-report advice with the reason attached.
const SERVER_RX_OTHER_ADVICE: ReadonlyMap<string, RxFailureAdvice> = new Map([
  ['override_not_found', {
    text: 'The audio device chosen for the radio was not found. Choose it again in the audio device settings on the station computer, then turn the audio on again.',
    code: 'rxAudioDeviceChoiceStale',
  }],
  ['no_rx_device', STATION_DEVICE_NEEDED],
  ['no_tx_device', STATION_DEVICE_NEEDED],
  ['topology_mismatch', STATION_DEVICE_NEEDED],
]);
const SUPPORT_REPORT: RxFailureAdvice = {
  text: 'Radio audio could not start. If it repeats, send a support report from the station.',
  code: 'rxAudioStartFailedOther',
};
/** The generic advice for an audio attach that did not come back (MOR-5837: also a recovery given up for silence). */
const ATTACH_FAILURE_ADVICE: RxFailureAdvice = {
  text: "Couldn't connect to station audio. Try reconnecting; if it repeats, send a support report from the station.",
  code: 'audioAttachFailed',
};

// The server names the holding program by its executable FILE name only. Show
// it only when it still looks like one (no path, no control characters, short).
const HOLDER_PROGRAM_NAME = /^[^\\/\u0000-\u001f\u007f]{1,64}$/;
// A published internal reason is a closed snake_case vocabulary. Anything
// else is not shown: the advice never carries a device name, a path or a
// serial number.
const RX_FAILURE_DETAIL_REASON = /^[a-z][a-z0-9_]{0,31}$/;
// MOR-5389: how long the read behind an unclassified refusal may take before
// the advice is shown without its reason.
const RX_FAILURE_DETAIL_READ_MS = 5_000;
// Typed capture-failure code → toast reason code. English failure text is
// never matched: the code classifies, the `reason` is display-only.
const TX_FAILURE_TOAST_CODES: Readonly<Record<TxCaptureFailureCode, string>> = {
  // Unreachable through _notifyTxStartFailure (cancelled is silent there);
  // listed so the record stays total.
  cancelled: 'txAudioStartFailed',
  permission: 'txAudioMicPermissionDenied',
  'insecure-context': 'txAudioInsecureContext',
  unsupported: 'txAudioCaptureUnsupported',
  capture: 'txAudioStartFailed',
  'device-missing': 'txAudioMicMissing',
  'device-substituted': 'txAudioInputDeviceSubstituted',
  'device-lost': 'txAudioDeviceLost',
  encoder: 'txAudioEncoderFailed',
  'sample-rate': 'txAudioSampleRateUnsupported',
};

/**
 * Sink for an operator-facing message: (level, message, code). `error` stays
 * until dismissed; `warning` is a transmission that works on something other
 * than the operator chose (MOR-5701).
 */
type OperatorNotifier = (
  level: 'warning' | 'error',
  message: string,
  code: string,
  params?: Record<string, string>,
) => void;

interface RxStartNotifications {
  retryPending(): boolean;
  clearFailures(codes: readonly string[]): void;
}

export interface AudioControllerBinding {
  remote(): boolean;
  ready(): boolean;
  epoch(): number;
  current(epoch: number): boolean;
  protocols(): string[];
  /** The controller session's role — the attach's `role` (an auxiliary
   *  client attaches as auxiliary; an attach without one is refused). */
  role(): ControllerRole;
  recover?(owner: object, epoch: number, report: (error: ControllerClientError | null) => void): Promise<RecoveryOutcome>;
  attached?(owner: object): void;
}

/** Stable per-page-context token so the server can coalesce this audio
 *  manager's reconnects (MOR-924). A soft_reconnect / audio re-arm drops the
 *  audio WS; the browser reopens it and re-sends ``audio_start`` carrying the
 *  same ``client_id``, letting the broadcaster drop the prior (now-zombie)
 *  subscription synchronously instead of fanning RX out to two subscribers
 *  until the half-open socket finally times out. Distinct AudioManager
 *  instances (a genuine second tab) get distinct ids and are NOT coalesced. */
function makeClientId(): string {
  const c = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto;
  if (c?.randomUUID) return c.randomUUID();
  return `audio-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

/** Rate the `audio_tx_format` ack names, or null when it names one we cannot
 *  deliver. Absent means the server predates the field: keep 48 kHz. */
function negotiatedTxSampleRate(value: unknown): number | null {
  if (value === undefined) return SAMPLE_RATE;
  if (typeof value !== 'number' || !Number.isInteger(value)) return null;
  return (TX_PCM_SAMPLE_RATES as readonly number[]).includes(value) ? value : null;
}

function preferredRxCodec(): 'opus' | 'pcm16' {
  const globals = globalThis as typeof globalThis & {
    __TAURI__?: unknown;
    __TAURI_INTERNALS__?: unknown;
  };
  if (globals.__TAURI__ !== undefined || globals.__TAURI_INTERNALS__ !== undefined) {
    return 'pcm16';
  }
  return typeof AudioDecoder === 'undefined' ? 'pcm16' : 'opus';
}

/** MOR-3823: a loopback page URL is NOT proof the reader sits at the
 *  station — the documented `ssh -L 8080:localhost:8080` tunnel
 *  (docs/guide/remote-operation.md) gives a remote user a localhost URL —
 *  and the controller MODE is not that signal either (a mode:"local" Core
 *  reports local to every LAN client). The web UI therefore never guesses:
 *  every USB pairing refusal shows the one neutral toast below, correct for
 *  a remote reader and for whoever runs the station alike. */

/** MOR-5389: the internal reason behind an RX-start refusal's category.
 *
 * The refusal frame carries the category only (MOR-3823), so the reason is
 * read from the retained `audioReceive.failure.detail` record. The server
 * records the failure before it answers the `audio_start`, so a read after
 * the frame shows that failure or a newer one. `null` when no reason can be
 * shown: the record is another failure's, or the read failed or ran out of
 * its time bound.
 */
async function readRxStartFailureDetailReason(category: string): Promise<string | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), RX_FAILURE_DETAIL_READ_MS);
  try {
    const response = await apiFetch('/api/v1/info', { signal: controller.signal, redirect: 'error' });
    if (!response.ok) return null;
    const info = (await response.json()) as InfoResponse | null;
    const failure = info?.audioReceive?.failure;
    const reason = failure?.detail?.reason;
    if (failure?.code !== 'core_rx_start_failed' || failure.reason !== category) return null;
    return typeof reason === 'string' && RX_FAILURE_DETAIL_REASON.test(reason) ? reason : null;
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

class AudioManager {
  private ws: MessageTransport | null = null;
  private readonly rxDiagnosticEnabled = import.meta.env.VITE_RX_AUDIO_DIAGNOSTIC === '1';
  private rxPlayer = new RxPlayer(this.rxDiagnosticEnabled);
  private rxDiagnosticOverlay: HTMLElement | null = null;
  private rxDiagnosticTimer: ReturnType<typeof setInterval> | null = null;
  private txMic: TxMic;
  private _rxEnabled = false;
  private _txEnabled = false;
  // Manager cancellation identity; internal TxMic teardown is still a genuine result.
  private txStartGeneration = 0;
  private appliedAudioConfig: Readonly<Partial<AudioRoutingConfig>> | null = null;
  private requestedAudioConfig: AudioRoutingConfig = {
    focus: 'both', split_stereo: false, main_gain_db: 0, sub_gain_db: 0,
  };
  private capabilitiesUnsubscribe: (() => void) | null = null;
  private backoff = BACKOFF_MIN;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  /** MOR-6805: which step a pending `reconnectTimer` runs — the epoch of a
   *  recovery probe (`_scheduleRecoveryProbe`), or null for an ordinary
   *  reconnect (`connect()`). The control-connected trigger replays the same
   *  step early; it never turns a pending probe into an upgrade. */
  private reconnectPendingProbeEpoch: number | null = null;
  private statsTimer: ReturnType<typeof setInterval> | null = null;
  private _listeners: Set<() => void> = new Set();
  // Stable identity for reconnect coalescing (MOR-924); see makeClientId.
  private readonly clientId = makeClientId();
  // Injected by frontend-runtime.ts, which owns the transport import;
  // lib/audio must not import it directly (radio-authority/structural-boundary).
  private _operatorNotifier: OperatorNotifier | null = null;
  private _rxStartNotifications: RxStartNotifications | undefined;
  private readonly rxStartFailureCodes = new Set<string>();
  private _lastRxResumeError: string | null = null;
  // MOR-4740: silent-while-fed episode detection over consecutive
  // audio_stats intervals (see AudioStatsUplink.rxSilentWhileFed). null =
  // no previous interval yet.
  private _lastStatsReceivedFrames: number | null = null;
  private _lastStatsScheduledFrames: number | null = null;
  private _rxSilentWhileFed = false;
  private _attachFailureNotified = false;
  /** True once any socket of this manager reached 'open' — page-load failures stay quiet. */
  private _everOpened = false;
  private controller: AudioControllerBinding | null = null;
  private txControllerEpoch = 0;
  // MOR-4591: true from a PTT press until stopTx (or a failed start).
  private rxHeldForTx = false;
  // MOR-5389: bumped by every RX attempt and every explicit stop. The advice
  // for an unclassified refusal waits for one read; an attempt that is no
  // longer the current one says nothing — the new one reports itself.
  private rxStartGeneration = 0;
  private nextRxStartAutomatic = false;
  private rxStartAutomatic = false;
  private rxSocketEpoch = 0;
  private rxNoiseRequested = false;
  private rxNoiseSettings = DEFAULT_RX_NOISE_SUPPRESSION_SETTINGS;
  private rxNoiseStorageFailed = false;
  private rxNoiseAck: RxNoiseSuppressionAck | null = null;
  private txAdmission: {
    promise: Promise<string | null>;
    resolve: (error: string | null) => void;
  } | null = null;

  // Reactive state (read externally)
  get rxEnabled(): boolean { return this._rxEnabled; }
  get txEnabled(): boolean { return this._txEnabled; }
  get wsConnected(): boolean { return this.ws?.state === 'open'; }
  get txSupported(): boolean { return TxMic.supported(); }

  constructor() {
    try {
      this.rxNoiseRequested = localStorage.getItem(RX_NOISE_SUPPRESSION_STORAGE_KEY) === 'true';
      const saved = JSON.parse(localStorage.getItem(RX_NOISE_SUPPRESSION_SETTINGS_STORAGE_KEY) ?? 'null');
      this.rxNoiseSettings = {
        strength: noiseSuppressionPercent(saved?.strength, this.rxNoiseSettings.strength),
        pauseSuppression: noiseSuppressionPercent(saved?.pauseSuppression, this.rxNoiseSettings.pauseSuppression),
      };
    } catch {
      this.rxNoiseStorageFailed = true;
    }
    let txFrames = 0;
    let droppedFrames = 0;
    this.txMic = new TxMic((data) => {
      // Gate on local _txEnabled (set immediately on startTx), not
      // getRadioState()?.ptt which has a full round-trip delay.
      // IC-7610 LAN audio: RX stops during TX (not full-duplex).
      if (!this._txEnabled || this.txAdmission !== null
        || (this.controller && !this.controller.current(this.txControllerEpoch))) {
        return;
      }
      
      if (this.ws?.state === 'open') {
        this.ws.send(data);
        txFrames++;
        if (txFrames <= 3 || txFrames % 50 === 0) {
          console.log(`[audio-ws] TX frame #${txFrames} sent, size=${data.byteLength}`);
        }
      } else {
        // Dropped! WS not ready
        droppedFrames++;
        if (droppedFrames <= 5) {
          console.warn(`[audio-ws] TX frame dropped, transport state=${this.ws?.state}`);
        }
      }
    }, (failure) => this._failTxAudio(failure), () => this._notifyTxInputFallback());
  }

  /** Inject (or clear, with null) the sink for audio-failure banners. */
  setOperatorNotifier(notify: OperatorNotifier | null, rxStart?: RxStartNotifications): void {
    this._operatorNotifier = notify;
    this._rxStartNotifications = rxStart;
  }

  setControllerBinding(binding: AudioControllerBinding): void {
    this.controller = binding;
    this.ensureCapabilitiesSubscription();
  }

  private ensureCapabilitiesSubscription(): void {
    if (this.capabilitiesUnsubscribe !== null) return;
    this.capabilitiesUnsubscribe = subscribeCapabilities(() => this.reconcileAudioCapabilities());
  }

  private reconcileAudioCapabilities(): void {
    const supported = getCapabilities()?.capabilities.includes('lan_dual_rx_audio_routing') === true;
    if (!supported) this._audioConfigPending = false;
    const desired = supported ? this.requestedAudioConfig : {
      focus: 'both' as const, split_stereo: false, main_gain_db: 0, sub_gain_db: 0,
    };
    const current = this.getAudioConfig();
    if (current.focus === desired.focus && current.split_stereo === desired.split_stereo
      && current.main_gain_db === desired.main_gain_db && current.sub_gain_db === desired.sub_gain_db) return;
    if (current.focus !== desired.focus) this.rxPlayer.setFocus(desired.focus);
    if (current.split_stereo !== desired.split_stereo) this.rxPlayer.setSplitStereo(desired.split_stereo);
    if (current.main_gain_db !== desired.main_gain_db) this.rxPlayer.setChannelGainDb('main', desired.main_gain_db);
    if (current.sub_gain_db !== desired.sub_gain_db) this.rxPlayer.setChannelGainDb('sub', desired.sub_gain_db);
    this.appliedAudioConfig = Object.freeze(this.getAudioConfig());
    this.notify();
  }

  /** Register a change callback for reactive UI updates. Returns unsubscribe fn. */
  onChange(fn: () => void): () => void {
    this._listeners.add(fn);
    return () => { this._listeners.delete(fn); };
  }

  private notify(): void {
    for (const fn of this._listeners) fn();
  }

  // ── RX ──

  getRxNoiseSuppression(): RxNoiseSuppressionState {
    const active = this.ws?.state === 'open' && this.canConfigureRx();
    const ack = active ? this.rxNoiseAck : null;
    return {
      requested: this.rxNoiseRequested,
      pending: active && this.rxNoiseRequested && ack === null,
      active,
      applied: this.rxNoiseRequested && ack?.applied === true,
      supported: ack?.supported ?? null,
      error: ack?.error ?? null,
      sampleRate: ack?.sampleRate ?? null,
      channels: ack?.channels ?? null,
      storageFailed: this.rxNoiseStorageFailed,
      settings: this.rxNoiseSettings,
    };
  }

  setRxNoiseSuppression(requested: boolean): void {
    if (requested === this.rxNoiseRequested) return;
    this.rxNoiseRequested = requested;
    this.rxNoiseAck = null;
    this.updateRxNoiseSuppression(RX_NOISE_SUPPRESSION_STORAGE_KEY, String(requested));
  }

  setRxNoiseSuppressionSettings(settings: Partial<RxNoiseSuppressionSettings>): void {
    const current = this.rxNoiseSettings;
    const strength = noiseSuppressionPercent(settings.strength, current.strength);
    const pauseSuppression = noiseSuppressionPercent(settings.pauseSuppression, current.pauseSuppression);
    if (strength === current.strength && pauseSuppression === current.pauseSuppression) return;
    this.rxNoiseSettings = { strength, pauseSuppression };
    this.updateRxNoiseSuppression(
      RX_NOISE_SUPPRESSION_SETTINGS_STORAGE_KEY, JSON.stringify(this.rxNoiseSettings),
    );
  }

  private updateRxNoiseSuppression(storageKey: string, value: string): void {
    try {
      localStorage.setItem(storageKey, value);
      this.rxNoiseStorageFailed = false;
    } catch {
      this.rxNoiseStorageFailed = true;
    }
    if (this.ws?.state === 'open' && this.canConfigureRx()) {
      this.ws.send(JSON.stringify({ type: 'audio_config', ...this.rxNoiseRequest() }));
    }
    this.notify();
  }

  private rxNoiseRequest() {
    const tags = getCapabilities()?.capabilities;
    return {
      rx_noise_suppression: this.rxNoiseRequested,
      ...(tags?.includes(RX_NOISE_SUPPRESSION_SETTINGS_TAG) ? {
        rx_noise_suppression_settings: {
          strength: this.rxNoiseSettings.strength,
          pause_suppression: this.rxNoiseSettings.pauseSuppression,
        },
      } : {}),
    };
  }

  private canConfigureRx(): boolean {
    return this._rxEnabled && (!this.controller?.remote()
      || (this.controller.ready() && this.controller.current(this.rxSocketEpoch)));
  }

  private sendRxStart(ws: MessageTransport): void {
    if (!this.canConfigureRx()) return;
    this.rxNoiseAck = null;
    // The first send belongs to startRx, including when it waits for socket open.
    // Later sends for the same demand come from socket reconnects.
    this.rxStartAutomatic = this.nextRxStartAutomatic;
    this.nextRxStartAutomatic = true;
    ws.send(JSON.stringify({
      type: 'audio_start',
      direction: 'rx',
      preferred_rx_codec: preferredRxCodec(),
      client_id: this.clientId,
      ...this.rxNoiseRequest(),
      ...(getCapabilities()?.capabilities.includes(RX_NOISE_SUPPRESSION_TAG)
        ? { focus: this.rxPlayer.focus } : {}),
    }));
  }

  startRx(options?: { automatic?: boolean }): void {
    this.ensureCapabilitiesSubscription();
    if (this.controller?.remote() && !this.controller.ready()) return;
    if (this._rxEnabled) return;
    this._rxEnabled = true;
    this.nextRxStartAutomatic = options?.automatic === true;
    this.rxStartGeneration += 1;
    setRxEnabled(true);
    // MOR-1822: a new LIVE request — nothing of it was live yet.
    setRxAudioStreaming(false);
    // MOR-3753: a new attempt supersedes a latched refusal; a fresh refusal
    // below re-latches it.
    setRxError(false);
    setRxAttemptFailed(false);
    const audioCfg = getCapabilities()?.audioConfig;
    if (audioCfg?.jitterFloorMs !== undefined && audioCfg?.jitterCeilingMs !== undefined) {
      this.rxPlayer.setJitterBounds(audioCfg.jitterFloorMs, audioCfg.jitterCeilingMs);
    }
    this.rxPlayer.start();
    this._startRxDiagnosticOverlay();
    this.connect();
    if (this.ws?.state === 'open') {
      this.sendRxStart(this.ws);
    }
    this.notify();
  }

  stopRx(options?: { automatic?: boolean }): void {
    this._clearRxDiagnosticOverlay();
    this._lastRxResumeError = null;
    // A new RX session starts the silent-while-fed diff from scratch.
    this._resetRxSilentWhileFed();
    // MOR-3753: an explicit stop clears a latched refusal — including the
    // no-op stop after a refusal already cleared the demand. Automatic
    // cleanup passes { automatic: true } and preserves the latch; it never
    // sets one.
    if (!options?.automatic) {
      this.controller?.attached?.(this);
      setRxError(false);
      setRxAttemptFailed(false);
      this.rxStartGeneration += 1;
    }
    if (!this._rxEnabled) return;
    this._rxEnabled = false;
    this.rxNoiseAck = null;
    setRxEnabled(false);
    if (this.ws?.state === 'open') {
      this.ws.send(JSON.stringify({ type: 'audio_stop', direction: 'rx' }));
    }
    this.rxPlayer.stop();
    this.maybeDisconnect();
    this.notify();
  }

  /** Apply MAIN/SUB focus + stereo split + per-channel gain (issue #753).
   *
   * Updates the local WebAudio graph and — when WS is open — sends the
   * ``audio_config`` message to the backend so it can set CI-V Phones L/R
   * Mix accordingly (handled server-side in #752/#755).  Gain values are
   * applied locally only; the backend does not receive them.
   *
   * WS-delivery semantics: if the audio WS is not yet open (user hasn't
   * started RX audio in the browser) we eagerly open it and queue the
   * pending focus/split pair; ``_flushPendingAudioConfig`` fires the
   * message once the socket is open.  Without this, clicking ACTIVATE on
   * MAIN/SUB was a no-op on the radio's own Phones L/R Mix because the
   * CI-V command never left the browser.
   */
  setAudioConfig(cfg: Partial<AudioRoutingConfig>): void {
    this.ensureCapabilitiesSubscription();
    this.requestedAudioConfig = { ...this.requestedAudioConfig, ...cfg };
    const supported = getCapabilities()?.capabilities.includes('lan_dual_rx_audio_routing') === true;
    if (!supported) {
      cfg = { focus: 'both', split_stereo: false, main_gain_db: 0, sub_gain_db: 0 };
      this._audioConfigPending = false;
    }
    this.audioConfigControllerEpoch = this.controller?.epoch() ?? 0;
    if (cfg.focus !== undefined) this.rxPlayer.setFocus(cfg.focus);
    if (cfg.split_stereo !== undefined) this.rxPlayer.setSplitStereo(cfg.split_stereo);
    if (cfg.main_gain_db !== undefined) this.rxPlayer.setChannelGainDb('main', cfg.main_gain_db);
    if (cfg.sub_gain_db !== undefined) this.rxPlayer.setChannelGainDb('sub', cfg.sub_gain_db);
    const applied = this.getAudioConfig();
    this.appliedAudioConfig = Object.freeze({
      ...this.appliedAudioConfig,
      ...(cfg.focus !== undefined && cfg.focus === applied.focus ? { focus: applied.focus } : {}),
      ...(cfg.split_stereo !== undefined ? { split_stereo: applied.split_stereo } : {}),
      ...(cfg.main_gain_db !== undefined ? { main_gain_db: applied.main_gain_db } : {}),
      ...(cfg.sub_gain_db !== undefined ? { sub_gain_db: applied.sub_gain_db } : {}),
    });
    this.notify();
    if (!supported) return;
    // Only the focus + split_stereo pair maps to CI-V; gain is local.
    if (cfg.focus === undefined && cfg.split_stereo === undefined) return;
    if (this.ws?.state === 'open') {
      this._flushPendingAudioConfig();
      return;
    }
    // WS not open — remember that the next open should flush the config,
    // and kick off the connect.  ``onopen`` will call the flush.
    this._audioConfigPending = true;
    this.connect();
  }

  private _audioConfigPending: boolean = false;
  private audioConfigControllerEpoch = 0;

  private _flushPendingAudioConfig(): void {
    if (getCapabilities()?.capabilities.includes('lan_dual_rx_audio_routing') !== true) {
      this._audioConfigPending = false;
      return;
    }
    if (this.controller?.remote() && !this.controller.current(this.audioConfigControllerEpoch)) {
      this._audioConfigPending = false;
      return;
    }
    if (this.ws?.state !== 'open') return;
    this.ws.send(JSON.stringify({
      type: 'audio_config',
      focus: this.rxPlayer.focus,
      split_stereo: this.rxPlayer.splitStereo,
      ...this.rxNoiseRequest(),
    }));
    this._audioConfigPending = false;
  }

  /** Current config snapshot — useful for UI state rehydration. */
  getAudioConfig(): AudioRoutingConfig {
    return {
      focus: this.rxPlayer.focus,
      split_stereo: this.rxPlayer.splitStereo,
      main_gain_db: this.rxPlayer.mainGainDb,
      sub_gain_db: this.rxPlayer.subGainDb,
    };
  }

  getAppliedAudioConfig(): Readonly<Partial<AudioRoutingConfig>> | null {
    return this.appliedAudioConfig;
  }

  setRxVolume(v: number): void {
    this.rxPlayer.volume = v;
  }

  // ── TX ──

  async startTx(): Promise<string | null> {
    if (this.controller?.remote() && !this.controller.ready()) return 'Удалённое управление недоступно.';
    const epoch = this.controller?.epoch() ?? 0;
    if (this._txEnabled) return this.txAdmission?.promise ?? null;
    const startGeneration = ++this.txStartGeneration;
    // MOR-3753: a new attempt supersedes a latched TX failure — cleared at
    // entry, after the guards, so a stale failure never outlives its retry
    // while the fresh capture is still pending.
    setTxError(false);
    // MOR-4591: receive playback is held from the press on. The microphone
    // is raw (MOR-4312, no browser echo canceller), so receive audio still
    // queued in the jitter buffer, or arriving while the radio keys, would
    // play from the speaker into the open microphone and go out on the air.
    this._holdRxForTx();
    try {
      return await this._startTxCapture(epoch, startGeneration);
    } finally {
      // Only the newest attempt may end the hold, and only when it did not
      // become a running transmission; stopTx() ends it otherwise.
      if (startGeneration === this.txStartGeneration && !this._txEnabled) this._releaseRxForTx();
    }
  }

  private async _startTxCapture(epoch: number, startGeneration: number): Promise<string | null> {
    let err: TxCaptureFailure | null;
    let captureEpoch = this.txMic.captureEpoch;
    try {
      const capture = this.txMic.start();
      captureEpoch = this.txMic.captureEpoch;
      err = await capture;
    } catch (error) {
      // TxMic.start() resolves a typed failure for every capture refusal and
      // never throws; an unexpected throw is converted into the same typed
      // failure path instead of propagating (MOR-4602). Only the current
      // capture and controller attempt may publish a new failure; an obsolete
      // attempt settles as the silent superseded marker.
      if (startGeneration !== this.txStartGeneration || captureEpoch !== this.txMic.captureEpoch
        || (this.controller && !this.controller.current(epoch))) {
        return 'TX MIC: capture start cancelled';
      }
      err = { code: 'capture', category: 'unexpected-throw', reason: String(error), at: Date.now() };
    }
    if (startGeneration !== this.txStartGeneration) return 'TX MIC: capture start cancelled';
    if (this.controller && !this.controller.current(epoch)) {
      this.txMic.stop();
      return 'Удалённое управление потеряно. Подключитесь заново.';
    }
    if (err) {
      // Reuse the existing RX stats socket; never open TX or a new connection
      // merely to report a capture failure. Periodic stats retain the category.
      this._sendAudioStats();
      this._notifyTxStartFailure(err);
      // MOR-3753: a genuine refusal latches the failed state; the silent
      // cancellation reason above latches nothing.
      if (err.code !== 'cancelled') setTxError(true);
      return err.reason;
    }
    if (!this.txMic.active) return 'TX MIC: capture stopped before start completed';
    let admission: Promise<string | null> | null = null;
    if (this.controller?.remote()) {
      let resolve!: (error: string | null) => void;
      admission = new Promise((settle) => { resolve = settle; });
      this.txAdmission = { promise: admission, resolve };
    }
    this._txEnabled = true;
    this.txControllerEpoch = epoch;
    setTxEnabled(true);
    // MOR-3753: a new attempt supersedes a latched TX failure.
    setTxError(false);
    this.connect();
    if (this.ws?.state === 'open') {
      this._sendTxStart(this.ws);
    }
    this.notify();
    return admission;
  }

  /** ``audio_start direction=tx`` followed at once by the facts of the open
   *  capture (MOR-5829). The two travel together because the server forgets
   *  the previous transmission's facts at every start. */
  private _sendTxStart(ws: MessageTransport): void {
    ws.send(JSON.stringify({ type: 'audio_start', direction: 'tx' }));
    const facts = this.txMic.inputFacts;
    if (facts) {
      const uplink: AudioTxInputUplink = { type: 'audio_tx_input', ...facts };
      ws.send(JSON.stringify(uplink));
    }
  }

  stopTx(options?: { automatic?: boolean }): void {
    ++this.txStartGeneration;
    // MOR-3753: an explicit stop clears a latched TX failure — including the
    // no-op stop after a failure already cleared the demand. Automatic safety
    // cleanup (ManagedTxController forceOff after _failTxAudio) passes
    // { automatic: true } so the latch survives the de-key instead of the UI
    // falsely returning to neutral/green.
    if (!options?.automatic) {
      this.controller?.attached?.(this);
      setTxError(false);
    }
    const admission = this.txAdmission;
    this.txAdmission = null;
    admission?.resolve('TX MIC: capture start cancelled');
    this.txMic.stop();
    this._releaseRxForTx();
    if (!this._txEnabled) return;
    this._txEnabled = false;
    setTxEnabled(false);
    if (this.ws?.state === 'open') {
      this.ws.send(JSON.stringify({ type: 'audio_stop', direction: 'tx' }));
    }
    if (admission !== null) {
      this.close();
      if (this._rxEnabled) this.connect();
    } else this.maybeDisconnect();
    this.notify();
  }

  /** Stop receive playback now and drop receive frames until released. */
  private _holdRxForTx(): void {
    if (this.rxHeldForTx) return;
    this.rxHeldForTx = true;
    this.rxPlayer.flush();
    // MOR-4740: a frame counted but not yet scheduled at the press must not
    // flag "silent while fed" against a sample taken during the hold.
    this._resetRxSilentWhileFed();
  }

  /** End the TX hold; the player re-primes cleanly on the next frame. */
  private _releaseRxForTx(): void {
    if (!this.rxHeldForTx) return;
    this.rxHeldForTx = false;
    this.rxPlayer.flush();
    // The hold flushed the schedule and dropped every frame that arrived
    // during it: the silent-while-fed comparison restarts from scratch, so
    // the hold/release boundary itself never raises the flag.
    this._resetRxSilentWhileFed();
  }

  /** Restart the received/scheduled diff behind rxSilentWhileFed: no previous
   *  sample, no latched episode. */
  private _resetRxSilentWhileFed(): void {
    this._lastStatsReceivedFrames = null;
    this._lastStatsScheduledFrames = null;
    this._rxSilentWhileFed = false;
  }

  /** A dead live socket under browser demand latches a fault per active
   *  direction — failed/red, never an endless yellow attempt. Silent when
   *  idle; a superseded socket cannot fault the live one. */
  private _latchSocketFault(ws: MessageTransport): void {
    if (this.ws !== ws) return;
    if (this._rxEnabled) setRxError(true);
    if (this._txEnabled) setTxError(true);
  }

  // ── WS lifecycle ──

  private async _reauthAndRetry(epoch: number): Promise<void> {
    // MOR-1822: the probe settles after LIVE was turned off and on again —
    // its verdict belongs to the superseded attempt, never the new one.
    const attempt = this.rxStartGeneration;
    const outcome = await this.controller?.recover?.(this, epoch, (error) => {
      this._notifyKeyedRefusal(error instanceof ControllerClientError ? error.code : null);
    });
    // MOR-5837: an inconclusive probe is no verdict. The retained key stays
    // unsent: another probe is scheduled first, and only its verdict re-opens
    // the audio upgrade. A stop is terminal — the operator is told once.
    if (outcome === 'inconclusive') { this._scheduleRecoveryProbe(epoch); return; }
    if (typeof outcome === 'object') { this._recoveryStopped(outcome.stopped, attempt === this.rxStartGeneration); return; }
    if ((!this._rxEnabled && !this._txEnabled) || this.ws !== null || this.reconnectTimer !== null) return;
    const delay = this.backoff;
    this.backoff = Math.min(Math.floor(this.backoff * 1.7), BACKOFF_MAX);
    this.reconnectPendingProbeEpoch = null;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.reconnectPendingProbeEpoch = null;
      this.connect();
    }, delay);
  }

  /** MOR-5837: ask the station again about the stored grant, on the same backoff, before any upgrade. */
  private _scheduleRecoveryProbe(epoch: number): void {
    if ((!this._rxEnabled && !this._txEnabled) || this.ws !== null || this.reconnectTimer !== null) return;
    const delay = this.backoff;
    this.backoff = Math.min(Math.floor(this.backoff * 1.7), BACKOFF_MAX);
    this.reconnectPendingProbeEpoch = epoch;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.reconnectPendingProbeEpoch = null;
      void this._reauthAndRetry(epoch);
    }, delay);
  }

  /** MOR-6805: the control channel is connected again — run a pending retry
   *  step now instead of at its backoff tick. The same step: a pending
   *  recovery probe stays a probe and never becomes an upgrade. Nothing
   *  pending means nothing to do; the timer stays the fallback and the
   *  backoff is untouched. With transmit demand nothing starts early.
   */
  notifyControlConnected(): void {
    if (this.reconnectTimer === null) return;
    // Receive demand only: an open would also restart the microphone.
    if (!this._rxEnabled || this._txEnabled) return;
    if (this.controller?.remote() && !this.controller.ready()) return;
    if (this.ws?.state === 'open' || this.ws?.state === 'connecting') return;
    const probeEpoch = this.reconnectPendingProbeEpoch;
    clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    this.reconnectPendingProbeEpoch = null;
    if (probeEpoch !== null) {
      void this._reauthAndRetry(probeEpoch);
    } else {
      this.connect();
    }
  }

  /** MOR-5837: recovery was given up — one notice, then the audio stays down until demanded again. */
  private _recoveryStopped(stop: RecoveryStop, currentAttempt: boolean): void {
    // MOR-1822: nothing will retry this attempt by itself — a LIVE request
    // still waiting for its first frame reads lost from here on.
    if (currentAttempt) setRxAttemptFailed(true);
    if (stop === 'unauthorized') this._notifyKeyedRefusal(RECOVERY_STOP_REASON.unauthorized);
    else this._operatorNotifier?.('error', ATTACH_FAILURE_ADVICE.text, ATTACH_FAILURE_ADVICE.code);
  }

  /** MOR-5728: the one-shot final refusal message, once per episode. */
  private _notifyKeyedRefusal(reason: string | null): void {
    console.warn(`[audio-ws] station refused the audio channel: ${reason ?? 'no reason given'}`);
    if (reason !== null) {
      this._operatorNotifier?.(
        'error',
        `Audio was refused by the station: ${reason}. Reconnect.`,
        'audioRefusedByStation',
        { reason },
      );
    } else {
      this._operatorNotifier?.(
        'error',
        'Audio was refused by the station: no reason given. Reconnect.',
        'audioRefusedNoReason',
      );
    }
  }

  private connect(): void {
    if (this.controller?.remote() && !this.controller.ready()) return;
    if (this.controller && !this.controller.remote() && !this.controller.ready()) {
      // MOR-3535: a local session is being re-acquired — defer the socket
      // while the re-acquire is in flight so it never races the fresh key
      // sessionless.
      if (canReconnectChannel() && this.reconnectTimer === null) {
        const delay = this.backoff;
        this.backoff = Math.min(Math.floor(this.backoff * 1.7), BACKOFF_MAX);
        this.reconnectPendingProbeEpoch = null;
        this.reconnectTimer = setTimeout(() => {
          this.reconnectTimer = null;
          this.reconnectPendingProbeEpoch = null;
          this.connect();
        }, delay);
      }
      return;
    }
    if (this.ws?.state === 'open' || this.ws?.state === 'connecting') {
      return;
    }
    this.close();

    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${location.host}/api/v1/audio`;
    const controller = this.controller;
    const protocols = controller?.protocols() ?? [];
    const epoch = controller?.epoch() ?? 0;
    this.rxSocketEpoch = epoch;
    const ws = currentBundle().openChannel('audio');
    this.ws = ws;
    ws.open(authenticatedWsUrl(url), controller !== null && protocols.length > 0
      ? { protocols, role: controller.role() }
      : undefined);

    let opened = false;
    ws.onOpen(() => {
      if (protocols.length > 0
        && (this.ws !== ws || this.controller?.current(epoch) !== true || ws.attachedProtocol !== protocols[0])) { ws.close(); return; }
      opened = true;
      this._attachFailureNotified = false;
      // MOR-5728: a genuine open ends the keyed-refusal episode (and arms the
      // page-load-quiet gate for the generic attach-failure notice).
      this._everOpened = true;
      this.controller?.attached?.(this);
      this.backoff = BACKOFF_MIN;
      setAudioConnected(true);
      // The link is back under live demand: a fault latched while it was
      // down no longer holds. A fresh refusal re-latches per direction.
      if (this._rxEnabled) setRxError(false);
      if (this._rxEnabled) setRxAttemptFailed(false);
      if (this._txEnabled) setTxError(false);
      console.log('[audio-ws] connected');
      if (this._rxEnabled) {
        // Idempotent resume nudge: if the AudioContext re-entered
        // 'suspended' while the WS was down (WKWebView backgrounding), wake
        // it as we resubscribe so streamed frames are not dropped.
        this.rxPlayer.start();
        this.sendRxStart(ws);
      }
      if (this._txEnabled) {
        this._sendTxStart(ws);
      }
      // If setAudioConfig was called before the WS was open, push the
      // cached focus/split pair now so the backend can update CI-V
      // Phones L/R Mix.  Keeps ACTIVATE on MAIN/SUB consistent regardless
      // of whether the user has started RX audio in the browser.
      if (this._audioConfigPending) {
        this._flushPendingAudioConfig();
      }
      this._startStatsTimer();
      this.rxPlayer.flush();
      this.notify();
    });

    ws.onBinary((data) => {
      if (this.ws !== ws || (protocols.length > 0 && this.controller?.current(epoch) !== true)) return;
      if (this._rxEnabled && this.rxStartFailureCodes.size > 0) this._clearRxStartFailures(data);
      if (this.rxHeldForTx) return;
      // MOR-1822: the first frame of this LIVE request — from here on the
      // stream was live, so a later drop is a loss, not a connection still
      // in progress. Only a frame the player accepts as RX audio ends the
      // wait: a binary packet the parser rejects is not a stream. A held or
      // superseded frame above never reached the player and does not count.
      if (this.rxPlayer.feed(data) && this._rxEnabled) setRxAudioStreaming(true);
    });

    ws.onText((text) => {
      if (this.ws !== ws || (protocols.length > 0 && this.controller?.current(epoch) !== true)) return;
      this._handleServerMessage(text);
    });

    // The transport closes the socket on error by itself (the old
    // `ws.onerror = () => ws.close()` wiring); latching is all that stays.
    ws.onError(() => {
      console.error('[audio-ws] error');
      this._latchSocketFault(ws);
    });

    // `close()` below unsubscribes this handler first — the old
    // `ws.onclose = null` — so an intentional close schedules no reconnect.
    this.closeUnsub = ws.onClose((info) => {
      console.warn(`[audio-ws] closed code=${info.code} reason=${info.reason}`);
      // Socket death under demand is a real fault; the TX admission path
      // below still owns its own resolve/notify/teardown unchanged.
      this._latchSocketFault(ws);
      this._clearStatsTimer();
      this.ws = null;
      this.rxNoiseAck = null;
      setAudioConnected(false);
      // MOR-5728: a keyed attach refused before open (the station's HTTP 403
      // reaches page script only as an anonymous 1006) re-claims the session
      // ONCE through the control channel's own claim path and retries ONCE
      // with the fresh key. The first refusal stays silent; only the failed
      // retry (or a failed re-claim) reports, once per episode. Keyless
      // failures — the page opens audio before the key exists — keep the
      // generic notice, and only once the channel has ever connected.
      let reauthOwnsReconnect = false;
      const keyedRefusal = !opened && protocols.length > 0 && this.controller !== null
        && this.controller.current(epoch) === true && canReconnectChannel();
      if (keyedRefusal && (this._rxEnabled || this._txEnabled)) {
        reauthOwnsReconnect = true;
        void this._reauthAndRetry(epoch);
      } else if (!opened && !this._attachFailureNotified && (this._rxEnabled || this._txEnabled)
        && this._everOpened
        && (protocols.length === 0 || this.controller?.current(epoch) === true)) {
        this._attachFailureNotified = true;
        this._operatorNotifier?.('error', ATTACH_FAILURE_ADVICE.text, ATTACH_FAILURE_ADVICE.code);
      }
      // MOR-3535: session-attached TX audio is pinned to its session — a
      // socket that dies together with the session never resumes on its own.
      // A start still awaiting its audio_tx_format acknowledgement fails on
      // ANY socket close, regardless of session currency: it never keyed the
      // radio, so there is nothing to resume, and holding it pending would
      // hang the caller's PTT press through an unbounded reconnect backoff.
      // MOR-6805: a suspension of the remote grant ended the operator's key,
      // so the microphone waits for a new press. A refused reopen may mean
      // the same when the socket was lost before the suspension. Any other
      // loss resumes.
      if (this._txEnabled
        && (this.txAdmission !== null
          || info.reason === TX_SUSPENDED_CLOSE_REASON
          || (keyedRefusal && this.controller?.remote())
          || (protocols.length > 0 && this.controller?.current(epoch) !== true))) {
        this._failTxAudio('Удалённое TX-аудио потеряно.');
      }
      // Decoder availability is a fact about the server we are talking to;
      // once the link is gone we no longer know it. Re-learned at the next
      // TX start (MOR-1791).
      this._setTxCodecFallback(false);
      this.notify();
      if (reauthOwnsReconnect) return;  // the re-auth retry owns the reconnect
      if ((!this._rxEnabled && !this._txEnabled) || !canReconnectChannel()) {
        // MOR-1822: this close schedules no retry while RX is demanded — the
        // attempt is over, so a request still waiting for its first frame
        // reads lost from here on, never connecting.
        if (this._rxEnabled) setRxAttemptFailed(true);
        return;
      }
      // Reconnect with backoff. The handle is cleared before connect() runs:
      // if connect() returns early because the controller is not ready, the
      // expired handle must not block the next deferred retry (MOR-6805).
      const delay = this.backoff;
      this.backoff = Math.min(Math.floor(this.backoff * 1.7), BACKOFF_MAX);
      this.reconnectPendingProbeEpoch = null;
      this.reconnectTimer = setTimeout(() => {
        this.reconnectTimer = null;
        this.reconnectPendingProbeEpoch = null;
        this.connect();
      }, delay);
    });
  }

  // ── TX codec negotiation (MOR-1791) ──
  //
  // The server answers every ``audio_start direction=tx`` with an
  // ``audio_tx_format`` ack naming the codec it can actually accept. Without
  // it, a server with no native opus codec drops every browser Opus frame
  // fail-closed: the radio keys and nothing reaches the air. Text frames on
  // this socket were previously discarded, so consuming them is additive on
  // both sides.

  /** True while browser TX is pinned to PCM16 because the server cannot
   *  decode Opus. Surfaced to the operator as a quiet status hint. */
  get txCodecFallback(): boolean { return this._txCodecFallback; }

  /** Codec the microphone is currently emitting, or null when not capturing. */
  get txCodec(): TxCodec | null { return this.txMic.codec; }

  private _txCodecFallback = false;

  private txAudioDiedCallbacks = new Set<() => void>();

  /** Notified when failed TX audio is torn down through _failTxAudio. */
  onTxAudioDied(callback: () => void): () => void {
    this.txAudioDiedCallbacks.add(callback);
    return () => this.txAudioDiedCallbacks.delete(callback);
  }

  private _handleServerMessage(raw: string): void {
    let msg: {
      type?: unknown; codec?: unknown; opus_decode?: unknown;
      sample_rate?: unknown; channels?: unknown; message?: unknown; reason?: unknown;
      rx_noise_suppression?: { supported?: unknown; applied?: unknown; error?: unknown } | null;
    };
    try {
      msg = JSON.parse(raw) as typeof msg;
    } catch {
      return;
    }
    if (msg?.type === 'error') {
      if (msg.message === SERVER_TX_REFUSAL
        || (this.controller?.remote()
          && (msg.message === 'controller_audio_busy' || msg.message === 'controller_invalid'))) {
        this._failTxAudio(msg.message);
      } else if (typeof msg.message === 'string'
        && msg.message.startsWith(SERVER_TX_DEVICE_REFUSAL_PREFIX)) {
        // MOR-6241: the server refused this transmit start alone (no playback
        // device for the radio on the station computer). Receive is untouched.
        this._failTxAudio(msg.message);
      } else if (typeof msg.message === 'string'
        && msg.message.startsWith(SERVER_RX_REFUSAL_PREFIX) && this._rxEnabled) {
        // End only failed RX demand; keep concurrent TX and allow an explicit
        // retry. Do not expose backend/native details in operator banners.
        // MOR-3753: stopRx cleared the demand, so latch the refusal itself —
        // demand alone would hide it as idle. Cleared by an explicit stop
        // or a new attempt; a failed retry re-latches.
        const automatic = this.rxStartAutomatic;
        this.stopRx();
        setRxError(true);
        // MOR-1822: the refusal ended the attempt — demand is gone and no
        // retry follows, so a request that never got its first frame reads
        // lost, never connecting.
        setRxAttemptFailed(true);
        if (automatic && this._rxStartNotifications?.retryPending()) return;
        // MOR-3823: the frame's `reason` is the publishable category. A USB
        // pairing refusal is actionable only on the station computer, but no
        // client-side signal proves the reader sits there (see above), so
        // every client gets the same neutral toast: no flags, no paths.
        if (typeof msg.reason === 'string' && SERVER_RX_DEVICE_REASONS.has(msg.reason)) {
          this._notifyRxStartFailure(STATION_DEVICE_NEEDED.text, STATION_DEVICE_NEEDED.code);
        } else if (msg.reason === SERVER_RX_DEVICE_IN_USE) {
          const holder = (msg as { holder?: unknown }).holder;
          const detailReason = (msg as { detailReason?: unknown }).detailReason;
          if (detailReason === 'card_held_not_listed') {
            // MOR-6256: the card is held, not absent — the advice says where
            // to look; no device, program or person name.
            this._notifyRxStartFailure(RX_AUDIO_CARD_HELD.text, RX_AUDIO_CARD_HELD.code);
          } else if (typeof holder === 'string' && HOLDER_PROGRAM_NAME.test(holder)) {
            this._notifyRxStartFailure(
              `The radio's audio input is in use by ${holder}. Close it, then turn the audio on again.`,
              'rxAudioDeviceInUseBy',
              { program: holder },
            );
          } else {
            this._notifyRxStartFailure(
              'The radio\'s audio input is in use by another program. Close it, then turn the audio on again.',
              'rxAudioDeviceInUse',
            );
          }
        } else if (msg.reason === 'audio_library_missing') {
          const reason = 'Audio library missing on the station computer. On Debian or Raspberry Pi OS, run sudo apt install libportaudio2, then restart RigPlane.';
          this._notifyRxStartFailure(reason, 'rxAudioStartFailed', { reason });
        } else {
          // MOR-5389: every category says what happened and what to try.
          // `other`, a category this client does not know, or a frame without
          // one gets the unclassified advice, which reads the reason first.
          const category = typeof msg.reason === 'string' ? msg.reason : undefined;
          const advice = category === undefined ? undefined : SERVER_RX_FAILURE_ADVICE.get(category);
          if (advice !== undefined) {
            this._notifyRxStartFailure(advice.text, advice.code);
          } else {
            void this._notifyUnclassifiedRxStartFailure(category);
          }
        }
      }
      return;
    }
    if (msg?.type === 'audio_format' && this.canConfigureRx()) {
      const status = msg.rx_noise_suppression;
      const applied = status?.applied === true;
      const error = typeof status?.error === 'string' ? status.error : null;
      const supported = typeof status?.supported === 'boolean' ? status.supported : null;
      // An off-ack from a preceding request cannot confirm a newly enabled filter.
      if (supported === true && !applied && error === null && this.rxNoiseRequested) return;
      if (applied && !this.rxNoiseRequested) return;
      this.rxNoiseAck = {
        supported,
        applied: supported === true && applied && error === null,
        error: error ?? (supported === null ? 'unavailable' : null),
        sampleRate: typeof msg.sample_rate === 'number' && Number.isFinite(msg.sample_rate)
          && msg.sample_rate > 0 ? msg.sample_rate : null,
        channels: typeof msg.channels === 'number' && Number.isInteger(msg.channels)
          && msg.channels > 0 ? msg.channels : null,
      };
      this.notify();
      return;
    }
    if (msg?.type !== 'audio_tx_format') return;
    const codec = msg.codec === 'pcm16' ? 'pcm16' : msg.codec === 'opus' ? 'opus' : null;
    if (codec === null) {
      if (this.txAdmission !== null) {
        this._failTxAudio('TX MIC: negotiated codec is not supported');
      }
      return;
    }
    // The ack names the rate the radio will play PCM16 at (MOR-1794). An
    // older server omits it; that keeps the 48 kHz the PCM leg always used.
    // A present-but-unusable rate is refused through the same fault path as
    // a PCM leg that will not start — never guessed and never played wrong.
    const sampleRate = negotiatedTxSampleRate(msg.sample_rate);
    if (sampleRate === null) {
      this._failTxAudio(
        `TX MIC: negotiated sample rate ${String(msg.sample_rate)} Hz is not supported`,
      );
      return;
    }

    const { switched, error } = this.txMic.applyServerCodec(codec, sampleRate);
    if (error !== null) {
      this._failTxAudio(error);
      return;
    }
    if (switched) {
      console.warn('[audio-ws] server cannot decode Opus — TX switched to PCM16');
    }
    this._setTxCodecFallback(msg.opus_decode === false);
    const admission = this.txAdmission;
    this.txAdmission = null;
    admission?.resolve(null);
  }

  private _notifyRxStartFailure(message: string, code: string, ...params: [Record<string, string>?]): void {
    if (this._operatorNotifier === null) return;
    this.rxStartFailureCodes.add(code);
    this._operatorNotifier('error', message, code, ...params);
  }

  private _clearRxStartFailures(data: ArrayBuffer): void {
    // A refusal can also be followed by audio_format. Wait for actual RX data.
    const frame = parseRxHeader(data);
    if (!frame || (frame.codec !== CODEC_PCM16 && frame.codec !== CODEC_OPUS)
      || (frame.channels !== 1 && frame.channels !== 2)
      || frame.sampleRate <= 0 || frame.payload.byteLength === 0
      || (frame.codec === CODEC_PCM16 && frame.payload.byteLength % (2 * frame.channels) !== 0)) return;
    const codes = [...this.rxStartFailureCodes];
    this.rxStartFailureCodes.clear();
    this._rxStartNotifications?.clearFailures(codes);
  }

  /** MOR-5389: the advice for an RX start failure that has none of its own:
   *  `other`, an unknown category, or a frame without one. The internal
   *  reason behind it names a device choice to make again or a device to
   *  choose on the station; for anything else the operator is asked for a
   *  support report, and the toast names the reason so it can be quoted. */
  private async _notifyUnclassifiedRxStartFailure(category: string | undefined): Promise<void> {
    if (this._operatorNotifier === null) return;
    const generation = this.rxStartGeneration;
    const reason = category === undefined ? null : await readRxStartFailureDetailReason(category);
    // The operator retried or stopped RX while the record was read.
    if (generation !== this.rxStartGeneration) return;
    const advice = reason === null ? undefined : SERVER_RX_OTHER_ADVICE.get(reason);
    this._notifyRxStartFailure(
      advice?.text ?? SUPPORT_REPORT.text,
      advice?.code ?? SUPPORT_REPORT.code,
      // The reason follows the advice, so the operator can quote it.
      ...(advice === undefined && reason !== null ? [{ reason }] : []),
    );
  }

  /** Surface a startTx failure to the operator. Operator-initiated
   *  cancellations are silent (a console line at most). */
  private _notifyTxStartFailure(failure: TxCaptureFailure): void {
    if (failure.code === 'cancelled') {
      console.log(`[audio-ws] TX start cancelled: ${failure.reason}`);
      return;
    }
    this._operatorNotifier?.(
      'error',
      `TX audio failed to start: ${failure.reason}`,
      TX_FAILURE_TOAST_CODES[failure.code],
      { reason: failure.reason },
    );
  }

  /**
   * MOR-5701: the saved TX input device was not there, so this capture
   * opened the default microphone. The transmission works, but it goes out
   * with a source the operator did not pick, so that is said, not logged
   * away. The saved choice is left alone.
   */
  private _notifyTxInputFallback(): void {
    this._operatorNotifier?.(
      'warning',
      'TX input device not found, using the default microphone',
      'txAudioInputDeviceMissing',
    );
  }

  /** End failed capture/codec audio and notify the existing canonical de-key path. */
  private _failTxAudio(failure: TxCaptureFailure | string): void {
    // A failure during preparation is returned by startTx, before TX admission.
    if (!this._txEnabled) return;
    const reason = typeof failure === 'string' ? failure : failure.reason;
    this.txAdmission?.resolve(reason);
    console.error(`[audio-ws] TX audio failed, stopping TX audio: ${reason}`);
    if (typeof failure === 'string') {
      // MOR-6241: the station lists no playback device for the radio — its
      // own advice, not "the transmission ended early".
      const stationDeviceMissing = failure.startsWith(SERVER_TX_DEVICE_REFUSAL_PREFIX);
      this._operatorNotifier?.(
        'error',
        stationDeviceMissing ? TX_STATION_DEVICE_MISSING.text : `TX audio failed: ${reason}`,
        failure === SERVER_TX_REFUSAL ? 'txAudioServerUnavailable'
          : stationDeviceMissing ? TX_STATION_DEVICE_MISSING.code
            : 'txAudioStopped',
      );
    } else {
      this._operatorNotifier?.(
        'error',
        `TX audio failed: ${reason}`,
        TX_FAILURE_TOAST_CODES[failure.code],
        { reason },
      );
    }
    this._setTxCodecFallback(false);
    this.stopTx();
    // MOR-3753: stopTx cleared the demand, so latch the failure itself —
    // demand alone would hide it as idle.
    setTxError(true);
    // Snapshot + isolate: one throwing subscriber must not starve the rest.
    for (const callback of [...this.txAudioDiedCallbacks]) {
      try {
        callback();
      } catch (error) {
        console.error('[audio-ws] TX audio-died subscriber failed', error);
      }
    }
  }

  private _setTxCodecFallback(active: boolean): void {
    if (active === this._txCodecFallback) return;
    this._txCodecFallback = active;
    setTxCodecFallback(active);
    this.notify();
  }

  // ── Link-quality uplink (MOR-585, ADR §3.6) ──
  //
  // While RX is active, periodically reports the player's link-quality
  // counters so the server can record them per client (the step-19
  // adaptive codec controller's client-side signal). Stats only — the
  // server changes no behavior on receipt.

  private _startRxDiagnosticOverlay(): void {
    if (!this.rxDiagnosticEnabled || this.rxDiagnosticOverlay || typeof document === 'undefined') return;
    try {
      const overlay = document.createElement('pre');
      overlay.dataset.rxAudioDiagnostic = '';
      overlay.setAttribute('aria-hidden', 'true');
      overlay.style.position = 'fixed';
      overlay.style.right = '4px';
      overlay.style.bottom = '4px';
      overlay.style.zIndex = '2147483647';
      overlay.style.pointerEvents = 'none';
      overlay.style.userSelect = 'none';
      overlay.style.margin = '0';
      overlay.style.padding = '6px';
      overlay.style.maxWidth = 'calc(100vw - 20px)';
      overlay.style.maxHeight = '30vh';
      overlay.style.overflow = 'hidden';
      overlay.style.backgroundColor = 'rgba(17, 17, 17, 0.93)';
      overlay.style.color = '#fff';
      overlay.style.font = '11px/1.3 monospace';
      this.rxDiagnosticOverlay = overlay;
      document.body.append(overlay);
      this._refreshRxDiagnosticOverlay();
      if (this.rxDiagnosticOverlay) {
        this.rxDiagnosticTimer = setInterval(() => this._refreshRxDiagnosticOverlay(), 1000);
      }
    } catch {
      this._clearRxDiagnosticOverlay();
    }
  }

  private _refreshRxDiagnosticOverlay(): void {
    try {
      const snapshot = this.rxPlayer.diagnosticSnapshot();
      if (!snapshot || !this.rxDiagnosticOverlay) return;
      const number = (value: number | null) => value === null ? 'unavailable' : value.toPrecision(4);
      const decoded = snapshot.preRouting;
      this.rxDiagnosticOverlay.textContent = [
        'RX diagnostic candidate | Physical output: unverified',
        `Context: ${snapshot.playback.contextState} | rate: ${number(snapshot.playback.sampleRate)}`,
        `Pre-routing: ${snapshot.decodedStatus} age ms=${number(snapshot.decodedAgeMs)} channels=${decoded?.channelCount ?? 'unavailable'} frames=${decoded?.frameCount ?? 'unavailable'}`,
        ...(decoded?.channels.map((channel, index) =>
          `ch${index}: RMS=${number(channel.rms)} peak=${number(channel.peak)}`) ?? []),
        `Volume=${number(snapshot.volume)} focus=${snapshot.focus} split=${snapshot.splitStereo}`,
        `Actual gain: pre=${number(snapshot.preGain)} main=${number(snapshot.mainGain)} sub=${number(snapshot.subGain)}`,
        `Sink selection capability: ${snapshot.sinkSelection} | output route: unverified`,
        `Received=${snapshot.playback.receivedFrames} valid=${snapshot.playback.validFrames} decoded=${snapshot.playback.decodedFrames}`,
        `Scheduled=${snapshot.playback.scheduledFrames} drops=${snapshot.droppedFrames} suspended=${snapshot.playback.suspendedDrops}`,
        `Underruns=${snapshot.underruns} scheduled ahead ms=${snapshot.bufferDepthMs}`,
      ].join('\n');
    } catch {
      this._clearRxDiagnosticOverlay();
    }
  }

  private _clearRxDiagnosticOverlay(): void {
    if (this.rxDiagnosticTimer !== null) clearInterval(this.rxDiagnosticTimer);
    this.rxDiagnosticTimer = null;
    this.rxDiagnosticOverlay?.remove();
    this.rxDiagnosticOverlay = null;
  }

  private _startStatsTimer(): void {
    if (this.statsTimer) return;
    this.statsTimer = setInterval(() => this._sendAudioStats(), AUDIO_STATS_INTERVAL_MS);
  }

  private _clearStatsTimer(): void {
    if (this.statsTimer) {
      clearInterval(this.statsTimer);
      this.statsTimer = null;
    }
  }

  private _sendAudioStats(): void {
    if (!this._rxEnabled || this.ws?.state !== 'open') return;
    const stats = this.rxPlayer.stats();
    const error = stats.playback?.contextState === 'suspended' && stats.playback.resumeOutcome === 'rejected'
      ? stats.playback.lastResumeError : null;
    if (error !== null && error !== this._lastRxResumeError) {
      this._operatorNotifier?.('error', 'Local audio could not resume. Check application sound permissions and output settings.', 'rxAudioResumeFailed');
    }
    if (error !== null) this._lastRxResumeError = error;
    else if (stats.playback?.resumeOutcome === 'resolved' || stats.playback?.contextState === 'unavailable') {
      this._lastRxResumeError = null;
    }
    // MOR-4740: frames keep arriving (receivedFrames grows) while nothing is
    // scheduled (scheduledFrames flat) between two consecutive intervals =
    // playback silent while fed (context 'interrupted', a frozen render
    // clock, …). Flag it in the uplink and warn once per episode; the
    // episode ends on the first interval where the schedule moves again
    // (or frames stop arriving). Suppressed while a PTT hold drops RX frames
    // before they reach the player — that silence is intentional; the
    // comparison itself resets on hold and release (see _holdRxForTx).
    const receivedFrames = stats.playback?.receivedFrames ?? null;
    const scheduledFrames = stats.playback?.scheduledFrames ?? null;
    const silentWhileFed = !this.rxHeldForTx && receivedFrames !== null && scheduledFrames !== null
      && this._lastStatsReceivedFrames !== null && this._lastStatsScheduledFrames !== null
      && receivedFrames > this._lastStatsReceivedFrames
      && scheduledFrames === this._lastStatsScheduledFrames;
    if (silentWhileFed && !this._rxSilentWhileFed) {
      console.warn(
        'AudioManager: RX frames arriving but playback silent — receivedFrames ' +
        'growing while scheduledFrames stays flat (rxSilentWhileFed).',
      );
    }
    this._rxSilentWhileFed = silentWhileFed;
    this._lastStatsReceivedFrames = receivedFrames;
    this._lastStatsScheduledFrames = scheduledFrames;
    const payload: AudioStatsUplink = {
      type: 'audio_stats',
      underruns: stats.underruns,
      buffer_depth_ms: stats.bufferDepthMs,
      dropped_frames: stats.droppedFrames,
      playback: stats.playback,
      microphoneCaptureError: this.txMic.lastCaptureFailureCategory,
      rxSilentWhileFed: silentWhileFed,
    };
    this.ws.send(JSON.stringify(payload));
  }

  /** Unsubscribe for the live channel's close handler (the old `ws.onclose = null`). */
  private closeUnsub: (() => void) | null = null;

  private close(): void {
    this._clearStatsTimer();
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
      this.reconnectPendingProbeEpoch = null;
    }
    const ws = this.ws;
    this.ws = null;
    this.rxNoiseAck = null;
    if (ws) {
      this.closeUnsub?.();
      this.closeUnsub = null;
      ws.close();
      setAudioConnected(false);
    }
  }

  private maybeDisconnect(): void {
    if (!this._rxEnabled && !this._txEnabled) {
      this._attachFailureNotified = false;
      this.close();
      this.notify();
    }
  }

  /** Full cleanup. Explicit by default: acknowledges latched audio errors.
   *  { automatic: true } forwards to stopRx/stopTx and preserves them. */
  destroy(options?: { automatic?: boolean }): void {
    this.capabilitiesUnsubscribe?.();
    this.capabilitiesUnsubscribe = null;
    this.stopRx(options);
    this.stopTx(options);
    this.close();
  }
}

export const audioManager = new AudioManager();

const publishRxNoiseSuppression = bindRxNoiseSuppression(
  (requested) => audioManager.setRxNoiseSuppression(requested),
  (settings) => audioManager.setRxNoiseSuppressionSettings(settings),
);
publishRxNoiseSuppression(audioManager.getRxNoiseSuppression());
audioManager.onChange(() => publishRxNoiseSuppression(audioManager.getRxNoiseSuppression()));

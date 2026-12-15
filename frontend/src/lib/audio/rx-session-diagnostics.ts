/**
 * RX session diagnostics recorder (MOR-5732) — the no-silent-failure record.
 *
 * When the operator turns radio audio on ("Live") and hears nothing, the
 * failure must leave a trace the support report can collect. This recorder
 * keeps the attach facts and a bounded ring of stop records — who ended each
 * RX session and the playback counters at that moment — and hands them to the
 * periodic ``audio_stats`` uplink (AudioManager._sendAudioStats). The server
 * side (src/rigplane/web/handlers/audio.py:_bounded_rx_session) allowlists
 * exactly these fields, retains them per client, exposes them through
 * ``/api/v1/runtime`` ``audioPlayback.clientSessions`` and logs each new stop
 * once — the Core log line is what the support bundle's logs contributor
 * collects.
 *
 * Closed typed fields only: no free text, no timestamps, no addresses, no
 * device labels and no sink ids (a sinkId is user data — see the
 * "must-not-leak" guard in rx-player.test.ts). The output device is recorded
 * as the closed class "default" | "non_default" | "unknown".
 */

import type { RxPlaybackDiagnostics, RxPlayer } from './rx-player';

export type RxContextState = RxPlaybackDiagnostics['contextState'];
export type RxResumeOutcome = RxPlaybackDiagnostics['resumeOutcome'];

/** Sink-selection capability of the playback context (matches the RX
 *  diagnostic overlay's vocabulary). */
export type RxSinkSelection = 'unavailable' | 'supported' | 'unsupported';
/** Closed output-device class — never the sinkId or label itself. */
export type RxSinkClass = 'default' | 'non_default' | 'unknown';

/** Who ended an RX session. Closed vocabulary; the server's wire allowlist
 *  accepts this set plus the values this client never emits
 *  (``attach_refused``, ``channel_lost``, ``context_suspended``,
 *  ``player_error``), reserved for other emitters of the same record. */
export type RxStopOriginator =
  | 'user_toggle'     // operator turned the radio audio ("Live") off
  | 'route_change'    // automatic stop by the presentation resource driver
  | 'server_refusal'  // the station's refusal frame ended the RX demand
  | 'page_unload';    // teardown (destroy) — page/app shutdown

export interface RxAttachRecord {
  contextState: RxContextState;
  sampleRate: number | null;
  sinkSelection: RxSinkSelection;
  sinkClass: RxSinkClass;
}

export interface RxStopRecord {
  /** Per-page monotone id; the server logs each new seq once. */
  seq: number;
  originator: RxStopOriginator;
  contextState: RxContextState;
  sampleRate: number | null;
  resumeOutcome: RxResumeOutcome;
  lastResumeError: string | null;
  receivedFrames: number;
  validFrames: number;
  decodedFrames: number;
  scheduledFrames: number;
  droppedFrames: number;
  suspendedDrops: number;
  underruns: number;
}

/** The ``rxSession`` member of the ``audio_stats`` uplink. Every field is
 *  optional from the receiving server's perspective (legacy clients send
 *  none); when present it must validate whole or it is dropped. */
export interface RxSessionDiagnosticsUplink {
  schemaVersion: 1;
  attach: RxAttachRecord | null;
  recentStops: RxStopRecord[];
  stopCount: number;
}

const MAX_COUNTER = 0xffffffff;
/** Bounded ring: the uplink carries at most this many stop records. */
export const MAX_RECENT_STOPS = 4;

function boundedCounter(value: number): number {
  return Number.isInteger(value) && value >= 0 ? Math.min(value, MAX_COUNTER) : 0;
}

export class RxSessionDiagnostics {
  private _attach: RxAttachRecord | null = null;
  private _recentStops: RxStopRecord[] = [];
  private _stopCount = 0;
  private _nextSeq = 1;

  /** Snapshot the attach facts of a fresh RX session (startRx). A new
   *  session replaces the previous attach record; stops stay ringed.
   *  ``playback`` may be absent in older test doubles — the record degrades
   *  to 'unavailable', never to a throw. */
  recordAttach(
    playback: RxPlaybackDiagnostics | undefined,
    sink: { selection: RxSinkSelection; sinkClass: RxSinkClass },
  ): void {
    this._attach = {
      contextState: playback?.contextState ?? 'unavailable',
      sampleRate: playback?.sampleRate ?? null,
      sinkSelection: sink.selection,
      sinkClass: sink.sinkClass,
    };
  }

  /** Snapshot who stopped RX and the player's counters at that moment. MUST
   *  run before RxPlayer.stop() — stop() resets the counters. */
  recordStop(originator: RxStopOriginator, stats: ReturnType<RxPlayer['stats']>): RxStopRecord {
    const playback: RxPlaybackDiagnostics | undefined = stats.playback;
    const record: RxStopRecord = {
      seq: this._nextSeq,
      originator,
      contextState: playback?.contextState ?? 'unavailable',
      sampleRate: playback?.sampleRate ?? null,
      resumeOutcome: playback?.resumeOutcome ?? 'not_attempted',
      lastResumeError: playback?.lastResumeError ?? null,
      receivedFrames: boundedCounter(playback?.receivedFrames ?? 0),
      validFrames: boundedCounter(playback?.validFrames ?? 0),
      decodedFrames: boundedCounter(playback?.decodedFrames ?? 0),
      scheduledFrames: boundedCounter(playback?.scheduledFrames ?? 0),
      droppedFrames: boundedCounter(stats.droppedFrames),
      suspendedDrops: boundedCounter(playback?.suspendedDrops ?? 0),
      underruns: boundedCounter(stats.underruns),
    };
    this._nextSeq = Math.min(this._nextSeq + 1, MAX_COUNTER);
    this._stopCount = Math.min(this._stopCount + 1, MAX_COUNTER);
    this._recentStops.push(record);
    if (this._recentStops.length > MAX_RECENT_STOPS) this._recentStops.shift();
    return record;
  }

  /** Detached uplink copy — the server retains what it receives, so later
   *  mutations here must never leak into a previously sent record. */
  uplink(): RxSessionDiagnosticsUplink {
    return {
      schemaVersion: 1,
      attach: this._attach === null ? null : { ...this._attach },
      recentStops: this._recentStops.map((stop) => ({ ...stop })),
      stopCount: this._stopCount,
    };
  }
}

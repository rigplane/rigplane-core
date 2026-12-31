/**
 * SystemController — owns system-level actions: power, client connect/disconnect,
 * frequency identification.
 *
 * connect()/disconnect() control the entire frontend connection lifecycle:
 * all WebSocket channels, audio, and MediaSession.
 */

import { disconnectAll as wsDisconnectAll, reconnectAll as wsReconnectAll, emitLocalNotification } from '$lib/transport/ws-client';
import { controllerClient, ControllerClientError, CONTROLLER_TOAST_CODES } from '$lib/transport/controller-client';
import { audioManager } from '$lib/audio/audio-manager';
import { destroyMediaSession, initMediaSession } from '$lib/media/media-session';
import { setRadioStatus } from '$lib/stores/connection.svelte';
import { resetRadioState } from '$lib/stores/radio.svelte';
import { setRxError, setTxError } from '$lib/stores/audio.svelte';
import { getAuthHeaders } from '$lib/auth';
import { apiFetch } from '$lib/api/api-fetch';

/**
 * One `/api/v1/eibi/identify` entry: `eibi.py: EiBiProvider.identify`, or the
 * FCC fallback (`_parse_fcc_pipe`), which alone sends city, state and source
 * and sends no `on_air_for_s`.
 */
export interface EibiStation {
  station: string;
  freq_khz: number;
  language_name: string;
  country: string;
  target: string;
  remarks: string;
  band: string;
  days: string;
  time_str: string;
  on_air: boolean;
  /** Seconds until the entry leaves the schedule. */
  on_air_for_s?: number;
  city?: string;
  state?: string;
  source?: string;
}

/**
 * One `/api/v1/eibi/identify` reply (`eibi.py: EiBiIdentifyResponse`): the
 * scheduled entries near the asked frequency, the asked frequency echoed
 * back, whether it is in an amateur segment of the server's band-plan
 * region, and the region the server classified with. All four are always
 * present — never optional — so a reply that lost one cannot name a station
 * from the schedule alone.
 */
export interface EibiResult {
  stations: EibiStation[];
  freq_hz: number;
  /** The frequency is in an amateur segment of the band-plan region. */
  amateur: boolean;
  /** The server's band-plan region the `amateur` flag was classified with. */
  region: string;
}

/**
 * One entry's card contract, checked on the way in (MOR-6492): every field
 * the card reads. `on_air_for_s` stays optional — the FCC fallback names no
 * schedule — but when present it must be a finite number, so a corrupt
 * expiry such as `"unknown"` cannot slip through and re-arm the lookup at
 * once through `NaN`.
 */
function isEibiStation(value: unknown): value is EibiStation {
  if (typeof value !== 'object' || value === null) return false;
  const station = value as Record<string, unknown>;
  const isText = (key: string): boolean => typeof station[key] === 'string';
  const isOptionalText = (key: string): boolean =>
    station[key] === undefined || typeof station[key] === 'string';
  return isText('station')
    && typeof station['freq_khz'] === 'number'
    && Number.isFinite(station['freq_khz'])
    && isText('language_name')
    && isText('country')
    && isText('target')
    && isText('remarks')
    && isText('band')
    && isText('days')
    && isText('time_str')
    && typeof station['on_air'] === 'boolean'
    && (station['on_air_for_s'] === undefined
      || (typeof station['on_air_for_s'] === 'number' && Number.isFinite(station['on_air_for_s'])))
    && isOptionalText('city')
    && isOptionalText('state')
    && isOptionalText('source');
}

/** The producer's reply contract, checked on the way in (MOR-6492). */
export function isEibiResult(value: unknown): value is EibiResult {
  if (typeof value !== 'object' || value === null) return false;
  const reply = value as Record<string, unknown>;
  return Array.isArray(reply['stations'])
    && reply['stations'].every(isEibiStation)
    && typeof reply['freq_hz'] === 'number'
    && Number.isFinite(reply['freq_hz'])
    && typeof reply['amateur'] === 'boolean'
    && typeof reply['region'] === 'string'
    && reply['region'] !== '';
}

export class SystemController {
  private _clientConnected = true;
  private _releaseBarrier: { run: () => Promise<void> } | null = null;
  /** The in-flight disconnect: its shared promise plus whether an explicit
   *  request joined this automatic operation and must be acknowledged at
   *  its completion (MOR-3753). */
  private _disconnectInFlight: { promise: Promise<void>; explicitJoin: boolean } | null = null;
  private _connectInFlight: Promise<void> | null = null;

  constructor(
    private readonly _effects = {
      destroyAudio: (options?: { automatic?: boolean }) => audioManager.destroy(options),
      disconnectWebSockets: () => wsDisconnectAll(),
      destroyMediaSession: () => destroyMediaSession(),
      setRadioDisconnected: () => setRadioStatus('disconnected'),
      resetRadioState: () => resetRadioState(),
      initMediaSession: () => initMediaSession(),
      reconnectWebSockets: () => wsReconnectAll(),
    },
  ) {}

  get clientConnected(): boolean {
    return this._clientConnected;
  }

  /** Register the sole opaque barrier awaited before disconnect teardown. */
  registerPreDisconnectBarrier(barrier: () => Promise<void>): () => void {
    if (this._releaseBarrier) {
      throw new Error('A pre-disconnect barrier is already registered');
    }
    const registration = { run: barrier };
    this._releaseBarrier = registration;
    return () => {
      if (this._releaseBarrier === registration) this._releaseBarrier = null;
    };
  }

  async powerOn(): Promise<void> {
    controllerClient.assertHostAction();
    const resp = await apiFetch('/api/v1/radio/power', {
      method: 'POST',
      headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
      body: JSON.stringify({ state: 'on' }),
    });
    if (!resp.ok) throw new Error(await resp.text());
  }

  async powerOff(): Promise<void> {
    controllerClient.assertHostAction();
    const resp = await apiFetch('/api/v1/radio/power', {
      method: 'POST',
      headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
      body: JSON.stringify({ state: 'off' }),
    });
    if (!resp.ok) throw new Error(await resp.text());
  }

  /** Stop the server's radio connection and its retries, for every page. */
  disconnectRadio(): Promise<void> {
    return this._radioLinkAction('/api/v1/radio/disconnect');
  }

  /** Ask the server for one radio connect; settles when that connect ends. */
  connectRadio(): Promise<void> {
    return this._radioLinkAction('/api/v1/radio/connect');
  }

  private async _radioLinkAction(path: string): Promise<void> {
    let reason: string;
    try {
      const resp = await apiFetch(path, { method: 'POST', headers: getAuthHeaders() });
      if (resp.ok) return;
      const body: { error?: string; message?: string } = await resp.json().catch(() => ({}));
      // The served session state already tells every page about this one.
      if (body.error === 'radio_session_busy') return;
      reason = body.message ?? `HTTP ${resp.status}`;
    } catch (error) {
      reason = error instanceof Error ? error.message : String(error);
    }
    emitLocalNotification('error', `Command failed: ${reason}`, 'commandExecutionFailed', { reason });
  }

  /** Disconnect all frontend channels: WS, audio, MediaSession. Default is
   *  an explicit disconnect, which acknowledges latched audio errors;
   *  { automatic: true } preserves them for the operator. */
  disconnect(options?: { automatic?: boolean }): Promise<void> {
    const automatic = options?.automatic === true;
    if (!automatic) {
      // State-only acknowledgement (MOR-3753): an explicit stop clears a
      // latched RX/TX error — also on the already-disconnected no-op path
      // and while coalescing with an in-flight disconnect — without
      // repeating media cleanup. Automatic calls neither clear nor
      // manufacture an error.
      setRxError(false);
      setTxError(false);
    }
    if (this._disconnectInFlight) {
      // MOR-3753: an explicit join is acknowledged at completion of THIS
      // shared teardown, not only here at entry — a failure arriving while
      // the barrier still holds (the retiring session's dying socket)
      // belongs to the operation this request is joining.
      if (!automatic) this._disconnectInFlight.explicitJoin = true;
      return this._disconnectInFlight.promise;
    }
    if (!this._clientConnected) return Promise.resolve();
    this._clientConnected = false;
    this._connectInFlight = null;
    if (controllerClient.remote) this._effects.destroyAudio(options);
    const barrier = this._releaseBarrier?.run;
    if (!barrier && !controllerClient.remote) {
      // MOR-3535: release the local session so the server frees this
      // client's TX hold immediately instead of waiting for the TTL.
      if (controllerClient.session) void controllerClient.release().catch(() => {});
      this._teardown(options);
      return Promise.resolve();
    }

    const operation = {
      // Assigned synchronously below, once the chain exists.
      promise: undefined as unknown as Promise<void>,
      explicitJoin: !automatic,
    };
    const inFlight = Promise.resolve()
      .then(barrier)
      .finally(async () => {
        try {
          const release = controllerClient.remote
            ? controllerClient.release()
            : controllerClient.session
              ? controllerClient.release().catch(() => undefined)
              : Promise.resolve();
          try { this._teardown(options); } finally { await release; }
        } finally {
          this._disconnectInFlight = null;
          // State-only acknowledgement of the shared operation, on rejection
          // as well — never a second media teardown (MOR-3753).
          if (operation.explicitJoin) {
            setRxError(false);
            setTxError(false);
          }
        }
      });
    operation.promise = inFlight;
    this._disconnectInFlight = operation;
    return inFlight;
  }

  private _teardown(options?: { automatic?: boolean }): void {
    // 1. Stop audio (RX/TX playback + audio WS). An automatic teardown
    //    preserves latched audio errors (MOR-3753); the default clears them.
    this._effects.destroyAudio(options);

    // 2. Close all WebSocket channels (control + scope + any named). This
    // synchronously flips `wsConnected` false via the control channel's
    // state-change callback (MOR-1419) — no separate HTTP flag to clear.
    this._effects.disconnectWebSockets();

    // 3. Stop MediaSession silent audio loop
    this._effects.destroyMediaSession();

    // 4. Clear stale state
    this._effects.setRadioDisconnected();
    this._effects.resetRadioState();
  }

  /** Reconnect all frontend channels. */
  connect(): void {
    if (this._disconnectInFlight || this._clientConnected) return;
    this._clientConnected = true;

    if (controllerClient.remote) {
      const pending = controllerClient.prepare().then(() => {
        if (this._connectInFlight !== pending || !this._clientConnected) return;
        this._effects.initMediaSession();
        this._effects.reconnectWebSockets();
      }).catch((error: unknown) => {
        if (this._connectInFlight !== pending) return;
        this._clientConnected = false;
        const failure = error instanceof ControllerClientError ? error : new ControllerClientError('controller_not_ready');
        emitLocalNotification('error', failure.message, CONTROLLER_TOAST_CODES[failure.code]);
      }).finally(() => {
        if (this._connectInFlight === pending) this._connectInFlight = null;
      });
      this._connectInFlight = pending;
      return;
    }

    // 1. Restart MediaSession
    this._effects.initMediaSession();

    // 2. Reconnect all WebSocket channels (control + scope + any named)
    this._effects.reconnectWebSockets();
  }

  async identifyFrequency(freqHz: number): Promise<EibiResult | null> {
    try {
      const resp = await apiFetch(`/api/v1/eibi/identify?freq=${freqHz}`, {
        headers: getAuthHeaders(),
      });
      if (!resp.ok) return null;
      // A reply that lost the contract (an older server, a proxy that
      // trimmed a field) names no station: the bar shows nothing rather
      // than a schedule-only name in an amateur segment (MOR-6492).
      const body: unknown = await resp.json();
      return isEibiResult(body) ? body : null;
    } catch {
      return null;
    }
  }
}

export const systemController = new SystemController();

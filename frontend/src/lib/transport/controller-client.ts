import { apiFetch, rawApiFetch } from '../api/api-fetch';
import { getAuthHeaders } from '../auth';
import { CONTROLLER_TOAST_CODES } from '../controller-toast-codes';
import { decodeControllerStatus, type ControllerStatus } from '../types/protocol';

export { CONTROLLER_TOAST_CODES };

// MOR-5837: a probe that never settles is no verdict either. Past this deadline
// it counts as unanswered, so the caller's next attempt is still scheduled.
const PROBE_DEADLINE_MS = 5_000;
// MOR-5837: unanswered probes one recovery may spend on its channel's backoff
// (1, 2, then 4 s) before it gives up. A probe that is refused at once makes
// the 17th fall about a minute after the drop; one that runs to its deadline
// each time, about two and a half minutes. Past it the owner tells the
// operator once instead of retrying forever without a word.
const UNANSWERED_PROBE_LIMIT = 17;
const UNREADABLE = Symbol('unreadable');

type Role = 'primary' | 'auxiliary';
export type PttStyle = 'latch' | 'momentary';
type Grant = { controller_key: string; generation: number; controller_role?: Role };
type Sender = (message: { type: 'controller_heartbeat' }) => void;

// English-stable fallback text for logs and no-code surfaces. The rendered
// UI text is localized: `ControllerClientError.code` is a wire-protocol
// reason code (the Python server emits the same snake_case codes in HTTP
// error bodies), and CONTROLLER_TOAST_CODES maps it to the camelCase toast
// code resolved via `core.toast.<code>` in the i18n catalogs (MOR-4250).
const messages = {
  controller_busy: 'Remote control is held by another client. Connect once it is released.',
  controller_invalid: 'The station denied access to remote control.',
  controller_lost: 'Remote control was lost. Reconnect.',
  controller_not_ready: 'The station is not ready for remote control yet.',
  controller_unsupported: 'The station does not support this control protocol.',
  controller_local_required: 'This action is only available on the local host.',
  remote_disabled: 'Remote control is disabled on this host.',
} as const;
type Code = keyof typeof messages;

export class ControllerClientError extends Error {
  constructor(readonly code: Code) { super(messages[code]); }

  static async fromResponse(response: Response): Promise<ControllerClientError | null> {
    if (response.status !== 403) return null;
    const value: unknown = await response.clone().json().catch(() => null);
    return record(value) && typeof value.error === 'string' && Object.hasOwn(messages, value.error)
      ? new ControllerClientError(value.error as Code) : null;
  }
}

type RefusalReporter = (error: ControllerClientError | null) => void;
/**
 * Why recovery was given up (MOR-5837): `unauthorized` — the station answered
 * the probe with 401, so the page's sign-in is refused and asking again sends
 * the same credentials; `unanswered` — no verdict came before the retry window
 * closed.
 */
export type RecoveryStop = 'unauthorized' | 'unanswered';
/**
 * What `recover()` settled on: `true` — the stored grant is confirmed or was
 * re-claimed, send it; `false` — terminal, the refusal was reported or the
 * owner's episode already ended; `'inconclusive'` — the station gave no
 * verdict, so the grant is kept unsent and the caller asks again (MOR-5837);
 * `{ stopped }` — terminal as well: recovery was given up, the grant stays
 * unsent, and the owner tells the operator once.
 */
export type RecoveryOutcome = boolean | 'inconclusive' | { readonly stopped: RecoveryStop };

/** The English-stable reason of a stop: the owners' notices and the log line. */
export const RECOVERY_STOP_REASON: Readonly<Record<RecoveryStop, string>> = {
  unauthorized: "the page's sign-in was refused (HTTP 401)",
  unanswered: 'the station gave no verdict before the retry window closed',
};

type Recovery = {
  phase: 'pending' | 'retry' | 'reported' | 'unanswered'; report: RefusalReporter;
  pending: Promise<RecoveryOutcome>; failure?: ControllerClientError | null;
  /** The grant this episode is about, and its probes in a row without a verdict (MOR-5837). */
  epoch: number; unanswered: number;
};

/** What one probe of the stored grant brought back; `body` is `UNREADABLE` when a 200's body could not be read. */
type Probe = {
  probe: Response; error: ControllerClientError | null;
  body: ControllerStatus | null | typeof UNREADABLE;
};

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** A session refusal that can pass: a 5xx in the station's place, or its session limit (429). */
const canPass = (status: number): boolean => status >= 500 || status === 429;

/**
 * `work` under a deadline: `null` when it failed, was cancelled through
 * `signal`, or did not settle within `ms`. The probe's own signal is aborted
 * in both cases, so a station that stopped answering holds nothing open.
 */
async function withinDeadline(
  work: (signal: AbortSignal) => Promise<Probe>, ms: number, signal?: AbortSignal,
): Promise<Probe | null> {
  const controller = new AbortController();
  const cancel = () => controller.abort(signal?.reason);
  if (signal?.aborted) cancel(); else signal?.addEventListener('abort', cancel, { once: true });
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      work(controller.signal).catch(() => null),
      new Promise<null>((resolve) => {
        timer = setTimeout(() => { controller.abort(); resolve(null); }, ms);
      }),
    ]);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', cancel);
  }
}

export class ControllerClient {
  #grant: Grant | null = null;
  private _remote = false;
  private _pttStyle: PttStyle | null = null;
  private _localSessions = false;
  private prepared = false;
  private primaryReady = false;
  private _epoch = 0;
  private reportedLoss = false;
  private pending: Promise<void> | null = null;
  private sender: Sender | null = null;
  private lastAck = 0;
  /**
   * The one heartbeat interval. Running without a grant it says that the
   * local session is still owed (MOR-4646): each tick asks for it again.
   */
  private timer: ReturnType<typeof setInterval> | null = null;
  /** The request for the owed session now on its way; never a second one beside it. */
  private claim: { abort: AbortController; askedAt: number } | null = null;
  private lateSessionGate: (() => boolean) | null = null;
  private losses = new Set<() => void>();
  private reauths = new Set<() => void>();
  private changes = new Set<() => void>();
  private children = new Set<{ resolve: () => void; reject: (error: Error) => void }>();
  private recoveries = new Map<object, Recovery>();
  private recoveryClaim: { epoch: number; promise: Promise<void> } | null = null;
  private refusals = new Set<RefusalReporter>();

  constructor(private readonly clock = () => performance.now()) {}

  get remote(): boolean { return this._remote; }
  get pttStyle(): PttStyle {
    // Legacy Core versions advertised only the controller mode.
    return this._pttStyle ?? (this._remote ? 'momentary' : 'latch');
  }
  get role(): Role { return this.#grant?.controller_role ?? 'primary'; }
  get epoch(): number { return this._epoch; }
  get session(): boolean { return this.#grant !== null; }
  get sessionMode(): boolean { return this._remote || this._localSessions; }
  get active(): boolean {
    return this.prepared && (this.#grant === null || !this._remote || this.primaryReady);
  }

  valid(epoch: number): boolean {
    return this.#grant !== null ? epoch === this._epoch : !this._remote;
  }

  current(epoch: number): boolean {
    return this.valid(epoch) && (this.#grant === null || this.active);
  }

  headers(): Record<string, string> {
    return this.#grant ? { 'X-RigPlane-Controller': this.#grant.controller_key } : {};
  }

  protocols(): string[] {
    if (this.#grant === null) {
      if (!this._remote) return [];
      throw new ControllerClientError('controller_lost');
    }
    return [`rigplane-controller-v1.${this.#grant.controller_key}`];
  }

  assertHostAction(): void {
    if (this.remote) throw new ControllerClientError('controller_local_required');
  }

  onLoss(callback: () => void): () => void {
    this.losses.add(callback); return () => { this.losses.delete(callback); };
  }

  /** Reattach channels after a claim, without the loss notification. */
  onReauth(callback: () => void): () => void {
    this.reauths.add(callback); return () => { this.reauths.delete(callback); };
  }

  /** MOR-4646: the page says when it may take a session it still owes; without a page nothing is asked. */
  setLateSessionGate(gate: () => boolean): () => void {
    this.lateSessionGate = gate;
    return () => { if (this.lateSessionGate === gate) this.lateSessionGate = null; };
  }

  onChange(callback: () => void): () => void {
    this.changes.add(callback); return () => { this.changes.delete(callback); };
  }

  onRefusal(callback: RefusalReporter): () => void {
    this.refusals.add(callback);
    return () => { this.refusals.delete(callback); };
  }

  attached(owner: object): void { this.recoveries.delete(owner); }

  /**
   * MOR-5837: the owner reopened its channel — the operator reopened the
   * panel. A refusal that was already reported must not outlive that: the
   * episode ends here and the stored grant is probed again before the
   * upgrade, so a grant the station dropped meanwhile is never sent. Nothing
   * else is touched. A recovery still running, its one owed retry and the
   * wait for the next probe are the station's to answer, and a resource
   * restart reopens the channel the same way, in the middle of an episode.
   */
  reset(owner: object): void {
    if (this.recoveries.get(owner)?.phase === 'reported') this.recoveries.delete(owner);
  }

  /** The owner survives media-resource retirement; only attachment or an operator reset ends it. */
  recover(owner: object, epoch: number, report: RefusalReporter,
    invalid = false, signal?: AbortSignal, waitForPrimary = true): Promise<RecoveryOutcome> {
    const previous = this.recoveries.get(owner);
    if (previous) {
      if (previous.phase === 'pending') return previous.pending;
      if (previous.phase === 'retry') {
        previous.phase = 'reported';
        try { previous.report(null); } catch { /* isolate subscribers */ }
        if (!waitForPrimary) {
          for (const child of this.children) child.reject(new ControllerClientError('controller_invalid'));
          this.children.clear();
        }
      }
      // MOR-5837: `unanswered` is the one settled phase that asks again — the
      // grant is still unconfirmed and the probes without a verdict are counted.
      if (previous.phase !== 'unanswered') return Promise.resolve(false);
    }
    if (!this.session && !this.recoveryClaim) return Promise.resolve(false);
    // Another grant is another episode: its count starts over.
    const unanswered = previous?.phase === 'unanswered' && previous.epoch === epoch ? previous.unanswered : 0;
    const recovery: Recovery = {
      phase: 'pending', report, epoch, unanswered, pending: Promise.resolve(false),
    };
    this.recoveries.set(owner, recovery);
    const current = () => this.recoveries.get(owner) === recovery;
    recovery.pending = (async () => {
      try {
        if (!invalid && epoch === this.epoch) {
          // A browser hides the upgrade response. A read-only HTTP gate distinguishes
          // an expired session from a transient media failure without dropping its grant.
          const probed = await withinDeadline((probeSignal) => rawApiFetch(
            this.remote ? '/api/v1/controller' : '/api/v1/managed-transmit',
            { headers: { ...getAuthHeaders(), ...this.headers() }, signal: probeSignal, redirect: 'error' },
          ).then(async (probe): Promise<Probe> => {
            const error = await ControllerClientError.fromResponse(probe);
            // MOR-5837: the body of a 200 is read apart from its decoding. A reply
            // cut off after its headers is not "another grant holds the session".
            const body = this.remote && probe.ok
              ? await probe.clone().json().then(decodeControllerStatus, (): typeof UNREADABLE => UNREADABLE) : null;
            return { probe, error, body };
          }), PROBE_DEADLINE_MS, signal);
          const probe = probed?.probe ?? null;
          const error = probed?.error ?? null;
          const body = probed?.body ?? null;
          // MOR-5837: the station's own 401 is terminal. The page's sign-in is
          // refused; asking again sends the same credentials.
          if (probe?.status === 401) return this.stop(recovery, 'unauthorized');
          // MOR-5837: no reply, a gateway's error in the station's place, or a
          // 200 that could not be read, is no verdict. The grant is neither
          // confirmed nor refuted: it is kept, nothing is re-claimed, and the
          // caller asks again on its backoff until the retry window closes.
          // Only the station's own refusal of the key, or a status that names
          // another grant, sends this session to a re-claim.
          if (probe === null || body === UNREADABLE
            || (!probe.ok && error?.code !== 'controller_invalid')) {
            recovery.unanswered += 1;
            if (recovery.unanswered >= UNANSWERED_PROBE_LIMIT) return this.stop(recovery, 'unanswered');
            recovery.phase = 'unanswered';
            return 'inconclusive';
          }
          const status = body;
          const unknownSession = this.remote && (status === null || status.mode !== 'remote'
            || status.state !== 'held' || status.generation !== this.#grant?.generation);
          if (error?.code !== 'controller_invalid' && !unknownSession
            && epoch === this.epoch && this.recoveryClaim?.epoch !== epoch) {
            if (current()) this.recoveries.delete(owner);
            return true;
          }
        }
        if (!current() || signal?.aborted) return false;
        if (this.recoveryClaim?.epoch === epoch) await this.recoveryClaim.promise;
        else if (epoch === this.epoch) {
          const promise = this.reacquire(signal);
          this.recoveryClaim = { epoch, promise };
          await promise;
        }
        if (!current() || signal?.aborted) return false;
        if (waitForPrimary) await this.waitForPrimary();
        recovery.phase = 'retry';
        return current() && !signal?.aborted;
      } catch (error) {
        if (current() && !signal?.aborted && recovery.phase !== 'reported') {
          recovery.phase = 'reported';
          recovery.failure = error instanceof ControllerClientError ? error : null;
          try { recovery.report(recovery.failure); } catch { /* isolate subscribers */ }
          for (const child of this.children) child.reject(recovery.failure ?? new ControllerClientError('controller_invalid'));
          this.children.clear();
        }
        return false;
      }
    })();
    return recovery.pending;
  }

  /**
   * MOR-5837: recovery is given up. The episode ends like a reported refusal
   * — nothing more is asked until the owner is reopened — and the log line
   * says why. The key itself is never written.
   */
  private stop(recovery: Recovery, stop: RecoveryStop): RecoveryOutcome {
    recovery.phase = 'reported';
    console.error(`[controller] recovery stopped: ${stop} — ${RECOVERY_STOP_REASON[stop]} `
      + `(grant generation ${this.#grant?.generation ?? 'none'}, ${recovery.unanswered} probes without a verdict)`);
    return { stopped: stop };
  }

  async request(path: string, init?: RequestInit): Promise<Response> {
    if (!this.session) return rawApiFetch(path, init);
    const epoch = this.epoch;
    const send = () => {
      const headers: Record<string, string> = {};
      new Headers(init?.headers).forEach((value, name) => { headers[name] = value; });
      if (this.session) {
        delete headers['x-rigplane-controller'];
      }
      return rawApiFetch(path, { ...init, headers: { ...headers, ...this.headers() } });
    };
    const response = await send();
    const error = await ControllerClientError.fromResponse(response);
    if (error?.code !== 'controller_invalid') return response;
    if ((init?.method ?? 'GET').toUpperCase() !== 'GET') throw error;
    if (init?.signal?.aborted) return response;
    const owner = {};
    const report: RefusalReporter = (failure) => {
      for (const callback of [...this.refusals]) { try { callback(failure); } catch { /* isolate subscribers */ } }
    };
    try {
      if ((await this.recover(owner, epoch, report, true, init?.signal ?? undefined)) !== true) {
        init?.signal?.throwIfAborted();
        throw this.recoveries.get(owner)?.failure ?? new ControllerClientError('controller_invalid');
      }
      let retry: Response;
      try { retry = await send(); } catch (error) {
        if (!init?.signal?.aborted) report(null);
        throw error;
      }
      const final = await ControllerClientError.fromResponse(retry);
      if (!retry.ok) {
        report(final);
        throw final ?? new ControllerClientError('controller_not_ready');
      }
      return retry;
    } finally {
      this.attached(owner);
    }
  }

  private changed(): void {
    for (const callback of [...this.changes]) { try { callback(); } catch { /* isolate subscribers */ } }
  }

  prepare(signal?: AbortSignal): Promise<void> {
    if (this.#grant) return Promise.resolve();
    if (this.pending) return this.pending;
    this.stopTimer(); // this claim decides anew whether a session is owed
    const epoch = this._epoch;
    const operation = Promise.resolve().then(() => this.acquire(epoch, signal)).catch((error: unknown) => {
      if (error instanceof ControllerClientError || signal?.aborted) throw error;
      throw new ControllerClientError('controller_not_ready');
    }).finally(() => {
      if (this.pending === operation) this.pending = null;
    });
    this.pending = operation;
    return operation;
  }

  private check(epoch: number, signal?: AbortSignal): void {
    signal?.throwIfAborted();
    if (epoch !== this._epoch) throw new ControllerClientError('controller_lost');
  }

  private async acquire(epoch: number, signal?: AbortSignal): Promise<void> {
    this.check(epoch, signal);
    this.reportedLoss = false;
    this._remote = !this._localSessions;
    this.prepared = false;
    this.changed();
    const statusResponse = await apiFetch('/api/v1/controller', { signal, redirect: 'error' });
    this.check(epoch, signal);
    const status: unknown = await statusResponse.json();
    if (!statusResponse.ok || !record(status) || status.protocol_version !== 1
      || (status.mode !== 'local' && status.mode !== 'remote')) {
      throw new ControllerClientError('controller_unsupported');
    }
    this.check(epoch, signal);
    const pttStyle = status.ptt_style;
    // Older stations may omit the field. An unknown advertised style must
    // never grant a latch that a newer producer might intend to forbid.
    this._pttStyle = pttStyle === undefined ? null : pttStyle === 'latch' ? 'latch' : 'momentary';
    if (status.mode === 'local') {
      this._remote = false;
      this.changed();
      // MOR-3535: local mode grants every browser its own session. An older
      // core that refuses the POST (or a transient failure) keeps today's
      // sessionless behaviour instead of failing the UI.
      let granted: { status: number; value: unknown } | null = null;
      try {
        granted = await this.postBrowser(signal);
        this.check(epoch, signal);
      } catch (error) {
        if (signal?.aborted || error instanceof ControllerClientError) throw error;
      }
      const grant = granted?.status === 201 ? this.decodeGrant(granted.value) : null;
      if (grant !== null) {
        this.adopt(grant);
        this._localSessions = true;
      } else if (this._localSessions) {
        const value = granted?.value;
        const code = record(value) && typeof value.error === 'string' && Object.hasOwn(messages, value.error)
          ? value.error as Code : 'controller_not_ready';
        throw new ControllerClientError(code);
      } else if (epoch === this._epoch && (granted === null || canPass(granted.status))) {
        // MOR-4646: the page goes on sessionless and asks again; any other
        // refusal stays final.
        console.error(`[controller] session request failed (${
          granted === null ? 'no answer' : `HTTP ${granted.status}`}), asking again`);
        this.startTimer();
      }
      this.prepared = true;
      this.changed();
      return;
    }
    this._remote = true;
    const { status: grantedStatus, value } = await this.postBrowser(signal);
    this.check(epoch, signal);
    if (grantedStatus !== 201) {
      const code = record(value) && typeof value.error === 'string'
        && Object.hasOwn(messages, value.error) ? value.error as Code : 'controller_not_ready';
      throw new ControllerClientError(code);
    }
    const grant = this.decodeGrant(value);
    if (grant === null) throw new ControllerClientError('controller_invalid');
    this.adopt(grant);
    this.changed();
  }

  private async postBrowser(signal?: AbortSignal): Promise<{ status: number; value: unknown }> {
    const response = await apiFetch('/api/v1/controller', {
      method: 'POST', signal, redirect: 'error',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind: 'browser' }),
    });
    return { status: response.status, value: await response.json() };
  }

  private decodeGrant(value: unknown): Grant | null {
    if (!record(value) || typeof value.controller_key !== 'string'
      || !/^[0-9a-f]{64}$/.test(value.controller_key)
      || typeof value.generation !== 'number' || !Number.isSafeInteger(value.generation) || value.generation < 0
      || value.ttl_ms !== 6000 || value.heartbeat_ms !== 2000
      || (value.controller_role !== undefined && value.controller_role !== 'primary' && value.controller_role !== 'auxiliary')) {
      return null;
    }
    return { controller_key: value.controller_key, generation: value.generation,
      controller_role: value.controller_role ?? 'primary' };
  }

  private adopt(grant: Grant): void {
    this.#grant = grant;
    this._epoch += 1;
    this.prepared = true;
    this.primaryReady = this.role === 'auxiliary';
    this.lastAck = this.clock();
    this.stopTimer();
    if (this.role === 'primary') this.startTimer();
  }

  private startTimer(): void { this.timer ??= setInterval(() => this.tick(), 2000); }

  private stopTimer(): void {
    if (this.timer !== null) clearInterval(this.timer);
    this.timer = null;
    this.claim?.abort.abort(); // no tick is left to end it
  }

  private tick(): void {
    if (this.#grant === null) {
      // A claim without an answer is dropped after one session lifetime.
      if (this.claim === null) void this.claimOwedSession();
      else if (this.clock() - this.claim.askedAt >= 6000) this.claim.abort.abort();
    } else if (this.clock() - this.lastAck >= 6000) this.lose();
    else if (this.primaryReady) this.sendHeartbeat();
  }

  private async readClaimStatus(signal: AbortSignal): Promise<{
    mode: 'local' | 'remote'; generation: unknown;
  } | null> {
    const response = await apiFetch('/api/v1/controller', { signal, redirect: 'error', cache: 'no-store' });
    if (!response.ok) return null;
    const status: unknown = await response.json();
    if (!record(status) || status.protocol_version !== 1
      || (status.mode !== 'local' && status.mode !== 'remote')) return null;
    return { mode: status.mode, generation: status.generation };
  }

  /**
   * MOR-4646: ask for the owed local session beside the live state; nothing
   * on the page changes until the grant is here. Adopting it re-attaches the
   * channels, and closing the control socket ends a held transmission at the
   * station. So a grant the page may not take now is handed back, and the
   * session stays owed.
   */
  private async claimOwedSession(): Promise<void> {
    if (!this.lateSessionGate?.()) return;
    const claim = { abort: new AbortController(), askedAt: this.clock() };
    const { signal } = claim.abort;
    this.claim = claim;
    let grant: Grant | null = null;
    let refused = false;
    let confirmedLocal = false;
    try {
      const status = await this.readClaimStatus(signal);
      refused = status?.mode === 'remote';
      if (status?.mode === 'local' && !signal.aborted && this.lateSessionGate?.()) {
        const granted = await this.postBrowser(signal);
        if (granted.status === 201) grant = this.decodeGrant(granted.value);
        if (grant === null) {
          refused = !canPass(granted.status);
        } else if (!signal.aborted) {
          // Both grant kinds have the same fields; a mode change advances the generation.
          const confirmed = await this.readClaimStatus(signal);
          refused = confirmed?.mode === 'remote';
          confirmedLocal = confirmed?.mode === 'local' && confirmed.generation === grant.generation;
        }
      }
    } catch { /* no answer: still owed */ }
    this.claim = null;
    const owed = !signal.aborted && this.#grant === null && this.timer !== null;
    if (owed && refused) this.stopTimer();
    if (grant === null) return;
    if (!owed || !confirmedLocal || !this.lateSessionGate?.()) {
      await this.handBack(grant).catch(() => { /* the server TTL reaps it */ });
    } else {
      this.adopt(grant);
      this._localSessions = true;
      this.changed();
      this.reattach();
    }
  }

  waitForPrimary(): Promise<void> {
    if (!this._remote && this.#grant === null) return Promise.resolve();
    if (this.#grant !== null && this.primaryReady) return Promise.resolve();
    if (this.#grant === null) return Promise.reject(new ControllerClientError('controller_lost'));
    return new Promise<void>((resolve, reject) => { this.children.add({ resolve, reject }); });
  }

  controlOpened(sender: Sender): void {
    if (this.#grant === null) return;
    this.primaryReady = true;
    if (this.role === 'primary') { this.sender = sender; this.sendHeartbeat(); }
    for (const child of this.children) child.resolve();
    this.children.clear();
    this.changed();
  }

  private sendHeartbeat(): void {
    try { this.sender?.({ type: 'controller_heartbeat' }); } catch { this.lose(); }
  }

  acknowledge(message: Record<string, unknown>): boolean {
    if (message.type !== 'controller_heartbeat') return false;
    if (this.#grant && message.generation !== this.#grant.generation) this.lose();
    else if (this.#grant && this.role === 'primary') this.lastAck = this.clock();
    return true;
  }

  private invalidate(preserveWaiters = false): void {
    this._epoch += 1;
    this.#grant = null;
    this.prepared = false;
    this.primaryReady = false;
    this.sender = null;
    this.stopTimer();
    if (!preserveWaiters) {
      for (const child of this.children) child.reject(new ControllerClientError('controller_lost'));
      this.children.clear();
    }
    this.changed();
  }

  lose(): void {
    if (this.reportedLoss) return;
    this.reportedLoss = true;
    this.invalidate();
    for (const callback of [...this.losses]) { try { callback(); } catch { /* isolate subscribers */ } }
  }

  /** Claim through prepare(), then retire the old channels and reattach. */
  reacquire(signal?: AbortSignal): Promise<void> {
    if (this.pending !== null) return this.pending;
    if (this.#grant === null) return this.prepare(signal);
    this.invalidate(true);
    const claim = this.prepare(signal);
    const reattach = () => this.reattach();
    // A failed claim also retires the old channels; no new grant means no reattach.
    void claim.then(reattach, reattach);
    return claim;
  }

  private reattach(): void {
    for (const callback of [...this.reauths]) { try { callback(); } catch { /* isolate subscribers */ } }
  }

  async release(): Promise<void> {
    this.recoveries.clear();
    this.recoveryClaim = null;
    const grant = this.#grant;
    this.reportedLoss = true;
    this.invalidate();
    if (!grant) return;
    const response = await this.handBack(grant);
    if (response !== null && !response.ok && response.status !== 403) {
      // A local session release is best-effort: the server TTL reaps it.
      if (!this._remote) return;
      throw new ControllerClientError('controller_not_ready');
    }
  }

  /** An auxiliary grant shares the native controller's session: never ended here. */
  private async handBack(grant: Grant): Promise<Response | null> {
    if (grant.controller_role === 'auxiliary') return null;
    return apiFetch('/api/v1/controller', {
      method: 'DELETE', headers: { 'X-RigPlane-Controller': grant.controller_key }, redirect: 'error',
    });
  }
}

export const controllerClient = new ControllerClient();

import { sameManagedTxState, type ManagedTxState } from './managed-state';
import { setTxError } from '../../stores/audio.svelte';

export type ManagedOperation = 'transmit_on' | 'force_off';
export type PttOperation = 'ptt_on' | 'ptt_off';
type Outcome = 'accepted' | 'rejected';

export class LocalTxRefusal extends Error {
  constructor(
    readonly operation: 'ptt_on' | 'transmit_on',
    readonly code: 'authority_unavailable' | 'tx_audio_unavailable',
    readonly detail?: string,
  ) { super(code); }
}

export interface ManagedTxDependencies {
  snapshot(): ManagedTxState;
  refresh(): Promise<void>;
  invalidate(): void;
  /** MOR-5457: drop the retained TX claim (intentional disconnect / radio change). */
  clearClaim?(): void;
  sendPtt(operation: PttOperation): Promise<Outcome>;
  submit(operation: ManagedOperation): Promise<Outcome>;
  /** Handles LocalTxRefusal as well as command/transport failures. */
  onLatchRefusal?(error?: unknown): void;
  /** Persists TOT and owns canonical projection invalidation on failure. */
  setTot(configuredSeconds: number | null): Promise<void>;
  /** Browser-only presentation clock; never a TX or transport authority. */
  onPresentationTick?(handler: () => void): () => void;
  /** Server-authority invalidation signal; browser transport seam only. */
  onAuthorityChanged?(handler: () => void): () => void;
  /** Monotonic revision of the last canonical snapshot the store applied. */
  snapshotRevision?(): number;
  startAudio(): Promise<string | null>;
  stopLocalAudio(options?: { automatic?: boolean }): void;
  onAudioDied(handler: () => void): () => void;
}

/** Cleanup fence for the ON cycle a superseding server RX snapshot may end. */
type OnCycle = { pending: true } | { cycle: number } | null;

/** Gesture/media orchestration around server-owned TX state. */
export class ManagedTxController {
  #state: ManagedTxState;
  /** MOR-4934: latched on the first fresh publish, reset only when a new
   *  authority context begins (`resetForNewAuthority`). Owns the "was it
   *  ever fresh" fact the surface reads; the pure projection carries none. */
  #everFresh = false;
  /** MOR-4934: latched when a press is refused for unavailable authority,
   *  cleared by the recovering fresh publish or a new authority context. */
  #refusedStalePress = false;
  #listeners = new Set<(state: ManagedTxState) => void>();
  #generation = 0;
  #flow: 'idle' | 'ptt' | 'transmit' = 'idle';
  #pttAttempted = false;
  #onCycle: OnCycle = null;
  #onCycleSerial = 0;
  #audioPreparation: Promise<string | null> | null = null;
  #audioNeedsCleanup = false;
  #forceOffInFlight: Promise<void> | null = null;
  #offAudioDied: () => void;
  #offPresentationTick: () => void;
  #offAuthorityChanged: () => void;

  constructor(private readonly dependencies: ManagedTxDependencies) {
    const initial = dependencies.snapshot();
    this.#everFresh = initial.fresh || initial.everFresh;
    this.#refusedStalePress = initial.refusedStalePress;
    this.#state = this.#view(initial);
    this.#offAudioDied = dependencies.onAudioDied(() => { void this.forceOff({ automatic: true }); });
    this.#offPresentationTick = dependencies.onPresentationTick?.(() => this.#publish()) ?? (() => {});
    this.#offAuthorityChanged = dependencies.onAuthorityChanged?.(() => { void this.refresh(); })
      ?? (() => {});
  }

  snapshot(): ManagedTxState { return this.#state; }

  subscribe(listener: (state: ManagedTxState) => void): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  async refresh(): Promise<void> {
    const onCycle = this.#onCycle;
    const revision = this.dependencies.snapshotRevision?.() ?? null;
    try { await this.dependencies.refresh(); } catch { this.dependencies.invalidate(); }
    this.#publish();
    if (
      onCycle !== null && 'cycle' in onCycle && onCycle === this.#onCycle
      && this.#flow !== 'idle'
      && (revision === null || (this.dependencies.snapshotRevision?.() ?? revision) > revision)
    ) {
      const state = this.dependencies.snapshot();
      if (state.fresh && state.intent === null) this.#cleanupSupersededOn();
    }
  }

  /**
   * The current authority went stale (connection loss, failed read): the
   * store projection goes stale, but the history stays — a fresh-then-stale
   * context must keep its fault line, and a refused press must stay visible
   * until a fresh snapshot supersedes it.
   */
  invalidate(): void {
    this.dependencies.invalidate();
    this.#publish();
  }

  /**
   * A genuinely new authority context begins (a different provider
   * generation, i.e. a different radio): the next context starts at "never
   * fresh" with no pending refusal, so one radio's history never leaks onto
   * another. Connection loss, reconnects, and teardown keep calling
   * `invalidate()` and preserve the history.
   */
  resetForNewAuthority(): void {
    this.#everFresh = false;
    this.#refusedStalePress = false;
    this.dependencies.invalidate();
    this.#publish();
  }

  clearClaim(): void {
    this.dependencies.clearClaim?.();
    this.#publish();
  }

  pttOn(): void {
    const generation = ++this.#generation;
    this.#flow = 'ptt';
    this.#pttAttempted = false;
    this.#onCycle = { pending: true };
    void this.#sendPttOn(generation);
  }

  async pttOff(options: { automatic?: boolean } = {}): Promise<void> {
    ++this.#generation;
    this.#flow = 'idle';
    const attempted = this.#pttAttempted;
    this.#pttAttempted = false;
    this.#onCycle = null;
    // MOR-3753: a user release/cancel acknowledges a latched failure; an
    // automatic release (releaseSession, gesture teardown) preserves it.
    if (!options.automatic) setTxError(false);
    this.#stopAudio({ automatic: options.automatic === true });
    try {
      if (attempted) await this.dependencies.sendPtt('ptt_off');
    } catch { this.dependencies.invalidate(); }
    finally { this.#publish(); }
  }

  transmitOn(): void {
    if (!this.dependencies.snapshot().fresh) {
      // The press stays visible (no silent failure): besides the toast the
      // seam already emits, the surface keeps its fault line up until a
      // fresh snapshot supersedes it — also before the first snapshot.
      this.#refusedStalePress = true;
      this.dependencies.onLatchRefusal?.(new LocalTxRefusal('transmit_on', 'authority_unavailable'));
      this.#publish();
      void this.refresh();
      return;
    }
    const generation = ++this.#generation;
    this.#flow = 'transmit';
    this.#onCycle = { pending: true };
    void this.#sendTransmitOn(generation);
  }

  async forceOff(options: { automatic?: boolean } = {}): Promise<void> {
    if (this.#forceOffInFlight !== null) {
      await this.#forceOffInFlight;
      if (!options.automatic) setTxError(false);
      return;
    }
    this.#forceOffInFlight = this.#forceOff(options);
    try { await this.#forceOffInFlight; }
    finally { this.#forceOffInFlight = null; }
  }

  async setTot(configuredSeconds: number | null): Promise<void> {
    if (configuredSeconds !== null
      && (!Number.isFinite(configuredSeconds) || configuredSeconds <= 0)) {
      throw new RangeError('Managed TOT must be a positive finite number or null');
    }
    try {
      await this.dependencies.setTot(configuredSeconds);
    } catch (error) {
      this.#publish();
      throw error;
    }
    this.#publish();
  }

  async #forceOff(options: { automatic?: boolean }): Promise<void> {
    ++this.#generation;
    this.#flow = 'idle';
    this.#pttAttempted = false;
    this.#onCycle = null;
    try { await this.dependencies.submit('force_off'); }
    catch { this.dependencies.invalidate(); }
    finally {
      if (!options.automatic) setTxError(false);
      this.#stopAudio({ automatic: options.automatic === true });
      this.#publish();
    }
  }

  async releaseSession(): Promise<void> {
    if (this.#flow === 'ptt' || this.#pttAttempted) await Promise.race([
      // Automatic safety cleanup: preserve a latched failure for the
      // operator instead of acknowledging it (MOR-3753).
      this.pttOff({ automatic: true }), new Promise<void>((resolve) => setTimeout(resolve, 500)),
    ]);
    else { ++this.#generation; this.#flow = 'idle'; this.#onCycle = null; this.#stopAudio(); }
  }

  abandonSession(): void {
    ++this.#generation;
    this.#flow = 'idle';
    this.#pttAttempted = false;
    this.#onCycle = null;
    this.#stopAudio();
    this.invalidate();
  }

  dispose(): void {
    ++this.#generation;
    this.#offAuthorityChanged();
    this.#offAudioDied();
    this.#offPresentationTick();
    this.#listeners.clear();
    this.#flow = 'idle';
    this.#pttAttempted = false;
    this.#onCycle = null;
    this.#stopAudio();
  }

  async #sendPttOn(generation: number): Promise<void> {
    const audioError = await this.#prepareAudio();
    if (generation !== this.#generation || this.#flow !== 'ptt') return;
    if (audioError !== null) { this.#refuseAudio('ptt_on', audioError); return; }
    this.#pttAttempted = true;
    let outcome: Outcome;
    try { outcome = await this.dependencies.sendPtt('ptt_on'); }
    catch { outcome = 'rejected'; }
    if (generation !== this.#generation || this.#flow !== 'ptt') return;
    if (outcome === 'accepted') {
      this.#completeOnCycle();
    } else {
      this.#onCycle = null;
      this.#pttAttempted = false;
      this.#flow = 'idle';
      this.#stopAudio();
    }
    this.#publish();
  }

  async #sendTransmitOn(generation: number): Promise<void> {
    const audioError = await this.#prepareAudio();
    if (generation !== this.#generation || this.#flow !== 'transmit') return;
    if (audioError !== null) { this.#refuseAudio('transmit_on', audioError); return; }
    if (this.#pttAttempted) {
      let released: Outcome;
      try { released = await this.dependencies.sendPtt('ptt_off'); }
      catch { released = 'rejected'; this.dependencies.invalidate(); }
      if (generation !== this.#generation || this.#flow !== 'transmit') return;
      if (released === 'rejected') {
        this.#onCycle = null;
        this.#flow = 'idle';
        this.#stopAudio();
        this.#publish();
        return;
      }
      this.#pttAttempted = false;
    }
    let outcome: Outcome;
    let failure: unknown;
    try { outcome = await this.dependencies.submit('transmit_on'); }
    catch (error) { outcome = 'rejected'; failure = error; }
    if (generation !== this.#generation || this.#flow !== 'transmit') return;
    if (outcome === 'accepted') {
      this.#completeOnCycle();
    } else {
      this.#onCycle = null;
      this.#flow = 'idle';
      this.#stopAudio();
      if (failure !== undefined) this.dependencies.invalidate();
      this.dependencies.onLatchRefusal?.(failure);
    }
    this.#publish();
  }

  #completeOnCycle(): void {
    this.#onCycle = { cycle: ++this.#onCycleSerial };
    void this.refresh();
  }

  #cleanupSupersededOn(): void {
    ++this.#generation;
    this.#flow = 'idle';
    this.#pttAttempted = false;
    this.#onCycle = null;
    this.#stopAudio();
    this.#publish();
  }

  #refuseAudio(operation: 'ptt_on' | 'transmit_on', detail: string): void {
    this.#onCycle = null;
    this.#flow = 'idle';
    this.dependencies.onLatchRefusal?.(new LocalTxRefusal(operation, 'tx_audio_unavailable', detail));
    this.#publish();
  }

  #prepareAudio(): Promise<string | null> {
    if (this.#audioPreparation !== null) return this.#audioPreparation;
    this.#audioNeedsCleanup = true;
    const preparation = (async () => {
      try { return await this.dependencies.startAudio(); }
      catch { return 'Audio preparation failed.'; }
    })().then((error) => {
      // A retired preparation cannot consume a newer attempt's cleanup.
      if (error !== null && this.#audioPreparation === preparation) this.#stopAudio();
      return error;
    });
    this.#audioPreparation = preparation;
    return preparation;
  }

  #stopAudio(options: { automatic?: boolean } = { automatic: true }): void {
    this.#audioPreparation = null;
    if (!this.#audioNeedsCleanup) return;
    this.#audioNeedsCleanup = false;
    this.dependencies.stopLocalAudio(options);
  }

  /**
   * Overlays the authority memory onto the pure projection. The projection
   * carries no history (always false there); the `||` lets a producer that
   * already knows pass its own value through (fakes, harnesses).
   */
  #view(next: ManagedTxState): ManagedTxState {
    const everFresh = next.everFresh || this.#everFresh;
    const refusedStalePress = next.refusedStalePress || this.#refusedStalePress;
    return everFresh === next.everFresh && refusedStalePress === next.refusedStalePress
      ? next
      : { ...next, everFresh, refusedStalePress };
  }

  /** An equal projection keeps the delivered object and notifies nobody. */
  #publish(): void {
    const next = this.dependencies.snapshot();
    if (next.fresh) {
      // Recovery supersedes the refusal (its toast already recorded it).
      this.#everFresh = true;
      this.#refusedStalePress = false;
    }
    const view = this.#view(next);
    if (sameManagedTxState(view, this.#state)) return;
    this.#state = view;
    for (const listener of this.#listeners) listener(view);
  }
}

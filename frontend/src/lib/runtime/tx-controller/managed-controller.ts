import { sameManagedTxState, type ManagedTxState } from './managed-state';
import { setTxError } from '../../stores/audio.svelte';

export type ManagedOperation = 'transmit_on' | 'force_off';
export type PttOperation = 'ptt_on' | 'ptt_off';
type StartOperation = 'ptt_on' | 'transmit_on';
type Outcome = 'accepted' | 'rejected';

export class LocalTxRefusal extends Error {
  constructor(readonly code: 'authority_unavailable') { super(code); }
}

export interface ManagedTxDependencies {
  snapshot(): ManagedTxState;
  refresh(): Promise<void>;
  invalidate(): void;
  /** MOR-5457: drop the retained TX claim (intentional disconnect / radio change). */
  clearClaim?(): void;
  sendPtt(operation: PttOperation): Promise<Outcome>;
  submit(operation: ManagedOperation): Promise<Outcome>;
  onLatchRefusal?(error?: unknown): void;
  /** MOR-6111: a start was refused or dropped because of the radio link. */
  onRadioLinkRefusal?(operation: StartOperation): void;
  /** MOR-6111: page-known radio-link liveness — the same `isLiveRadioAvailable`
   * check `sendCommand` applies to a hold, wired in browser-dependencies to
   * stay inert while the control session is down. Absent in unit fakes. */
  isLiveRadioAvailable?: () => boolean;
  /** A stop the page asked for did not go through; the page shows one notice. */
  onStopFailed?(error?: unknown): void;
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
  #listeners = new Set<(state: ManagedTxState) => void>();
  #generation = 0;
  #flow: 'idle' | 'ptt' | 'transmit' = 'idle';
  #pttAttempted = false;
  #stopPress = false;
  #latchStopUnconfirmed = false;
  #latchGeneration: number | null = null;
  #onCycle: OnCycle = null;
  #onCycleSerial = 0;
  #audioPreparation: Promise<boolean> | null = null;
  #audioNeedsCleanup = false;
  #forceOffInFlight: Promise<void> | null = null;
  #submitInFlight = false;
  #disposed = false;
  #offAudioDied: () => void;
  #offPresentationTick: () => void;
  #offAuthorityChanged: () => void;

  constructor(private readonly dependencies: ManagedTxDependencies) {
    this.#state = dependencies.snapshot();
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
    if (this.#state.fresh && this.#state.intent !== 'latched') this.#latchStopUnconfirmed = false;
    if (
      onCycle !== null && 'cycle' in onCycle && onCycle === this.#onCycle
      && this.#flow !== 'idle'
      && (revision === null || (this.dependencies.snapshotRevision?.() ?? revision) > revision)
    ) {
      const state = this.dependencies.snapshot();
      if (state.fresh && state.intent === null) {
        this.#cleanupSupersededOn();
      } else if (state.fresh && this.#flow === 'transmit' && state.intent === 'momentary') {
        this.#latchGeneration = null;
      }
    }
  }

  invalidate(): void {
    this.dependencies.invalidate();
    this.#publish();
  }

  clearClaim(): void {
    this.dependencies.clearClaim?.();
    this.#publish();
  }

  pttOn(): boolean {
    if (this.#hasOwnLatch()) {
      this.#stopPress = true;
      void this.forceOff();
      return true;
    }
    this.#stopPress = false;
    if (this.#radioLinkDown()) {
      this.#refuseLocalStart('ptt_on');
      return false;
    }
    const generation = ++this.#generation;
    this.#flow = 'ptt';
    this.#pttAttempted = false;
    this.#onCycle = { pending: true };
    void this.#sendPttOn(generation);
    return true;
  }

  async pttOff(options: { automatic?: boolean } = {}): Promise<void> {
    // The release of a stop press repeats a stop that is not confirmed yet.
    // The repeat is silent: the press already reported (MOR-6352).
    if (this.#stopPress && this.#latchStopUnconfirmed) void this.forceOff({ repeat: true });
    ++this.#generation;
    this.#flow = 'idle';
    this.#stopPress = false;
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
    if (this.#stopPress) {
      this.#stopPress = false;
      // The repeat is silent: the press already reported (MOR-6352).
      if (this.#hasOwnLatch()) void this.forceOff({ repeat: true });
      return;
    }
    if (this.#radioLinkDown() || !this.dependencies.snapshot().fresh) {
      this.#refuseLocalStart('transmit_on');
      return;
    }
    const generation = ++this.#generation;
    this.#flow = 'transmit';
    this.#onCycle = { pending: true };
    void this.#sendTransmitOn(generation);
  }

  async forceOff(options: { automatic?: boolean; repeat?: boolean } = {}): Promise<void> {
    if (this.#forceOffInFlight !== null && this.#flow === 'idle' && !this.#hasOwnLatch()) {
      await this.#forceOffInFlight;
      if (!options.automatic) setTxError(false);
      return;
    }
    const inFlight = this.#forceOff(options);
    this.#forceOffInFlight = inFlight;
    try { await inFlight; }
    finally { if (this.#forceOffInFlight === inFlight) this.#forceOffInFlight = null; }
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

  async #forceOff(options: { automatic?: boolean; repeat?: boolean }): Promise<void> {
    const automatic = options.automatic === true;
    const repeat = options.repeat === true;
    const ownTxActive = this.#flow !== 'idle' || this.#hasOwnLatch();
    if (this.#hasOwnLatch() && !automatic) this.#latchStopUnconfirmed = true;
    const generation = ++this.#generation;
    const latch = this.#latchGeneration;
    this.#flow = 'idle';
    this.#pttAttempted = false;
    this.#onCycle = null;
    let stopped = false;
    let failure: unknown;
    try {
      if (await this.dependencies.submit('force_off') === 'accepted') {
        stopped = true;
        if (latch === this.#latchGeneration) this.#latchStopUnconfirmed = false;
      }
    }
    catch (error) { failure = error; this.dependencies.invalidate(); }
    finally {
      if (!automatic) setTxError(false);
      if (generation === this.#generation) this.#stopAudio({ automatic });
      this.#publish();
    }
    if (!stopped && !repeat && !this.#disposed && (!automatic || ownTxActive)) {
      this.dependencies.onStopFailed?.(failure);
    }
  }

  async releaseSession(): Promise<void> {
    this.#stopPress = false;
    this.#latchStopUnconfirmed = false;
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
    this.#stopPress = false;
    this.#latchStopUnconfirmed = false;
    this.#pttAttempted = false;
    this.#onCycle = null;
    this.#stopAudio();
    this.invalidate();
  }

  /**
   * MOR-6111: a local start refused before anything new was sent (link not
   * live, or snapshot not fresh). A held first tap owns the keyed radio,
   * so it is released through the existing automatic hold release — which
   * sends `ptt_off` when `ptt_on` was sent, closes the microphone and goes
   * idle — before the one notice: the radio-link one when the link is
   * down, the latch-refusal one when only the snapshot is not fresh. A
   * latched transmission that is on (flow 'transmit') is not touched.
   */
  #refuseLocalStart(operation: StartOperation): void {
    const linkDown = this.#radioLinkDown();
    if (this.#flow === 'ptt') void this.pttOff({ automatic: true });
    if (linkDown) this.dependencies.onRadioLinkRefusal?.(operation);
    else this.dependencies.onLatchRefusal?.(new LocalTxRefusal('authority_unavailable'));
    void this.refresh();
  }

  #radioLinkDown(): boolean {
    return this.dependencies.isLiveRadioAvailable?.() === false;
  }

  /**
   * MOR-6111: the provider generation changed while a start was still
   * waiting for the microphone and nothing was sent yet. Drop it the way
   * an unsent abandon does — the microphone closes, the flow goes idle, a
   * later release sends nothing and a new press works — and say so once
   * through the radio-link notice: the radio connection was replaced, the
   * control link is fine and the user has nothing to reconnect. A start that
   * was already sent, and a transmission that is on, are not touched.
   */
  dropUnsentStart(): void {
    if (this.#flow === 'idle' || this.#onCycle === null || !('pending' in this.#onCycle)) return;
    if (this.#audioPreparation === null) return;
    if (this.#flow === 'transmit') {
      if (this.#submitInFlight) return;
    } else if (this.#pttAttempted || this.#submitInFlight) return;
    const operation = this.#flow === 'transmit' ? 'transmit_on' : 'ptt_on';
    this.abandonSession();
    this.dependencies.onRadioLinkRefusal?.(operation);
  }

  dispose(): void {
    this.#disposed = true;
    ++this.#generation;
    this.#offAuthorityChanged();
    this.#offAudioDied();
    this.#offPresentationTick();
    this.#listeners.clear();
    this.#flow = 'idle';
    this.#stopPress = false;
    this.#latchStopUnconfirmed = false;
    this.#pttAttempted = false;
    this.#onCycle = null;
    this.#stopAudio();
  }

  async #sendPttOn(generation: number): Promise<void> {
    if (!await this.#prepareAudio()) return;
    if (generation !== this.#generation || this.#flow !== 'ptt') return;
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
    if (!await this.#prepareAudio()) return;
    if (generation !== this.#generation || this.#flow !== 'transmit') return;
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
    this.#submitInFlight = true;
    this.#latchGeneration = generation;
    try { outcome = await this.dependencies.submit('transmit_on'); }
    catch (error) { outcome = 'rejected'; failure = error; }
    finally { this.#submitInFlight = false; }
    // A transmit_on that reaches the station after the stop can still latch (MOR-5766).
    if (generation !== this.#generation || this.#flow !== 'transmit') return;
    if (outcome === 'accepted') {
      this.#latchStopUnconfirmed = false;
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

  #hasOwnLatch(): boolean {
    return this.#latchStopUnconfirmed || (this.#flow === 'transmit' && this.#latchGeneration === this.#generation);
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

  #prepareAudio(): Promise<boolean> {
    if (this.#audioPreparation !== null) return this.#audioPreparation;
    this.#audioNeedsCleanup = true;
    const preparation = (async () => {
      try { return await this.dependencies.startAudio() === null; }
      catch { return false; /* local media refusal */ }
    })().then((ready) => {
      // A retired preparation cannot consume a newer attempt's cleanup.
      if (!ready && this.#audioPreparation === preparation) this.#stopAudio();
      return ready;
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

  /** An equal projection keeps the delivered object and notifies nobody. */
  #publish(): void {
    const next = this.dependencies.snapshot();
    if (sameManagedTxState(next, this.#state)) return;
    this.#state = next;
    for (const listener of this.#listeners) listener(next);
  }
}

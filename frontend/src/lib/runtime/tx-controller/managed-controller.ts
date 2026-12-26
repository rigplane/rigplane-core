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
  /** MOR-5766: own key sent with no readable answer yet; stale data then read uncertain. */
  noteKeySent?(): void;
  /** MOR-5766: the key command was answered (accepted, or failed without a
   * readable answer) — a positive receive applied after it may end the claim. */
  noteKeyAnswered?(): void;
  /** MOR-5766: the key command was refused — its claim ends. */
  clearKeyClaim?(): void;
  /** MOR-5766: a thrown key error that refuses (the station's denial below
   * 500, or a local refusal with nothing sent) — not an unreadable failure
   * that may still have keyed the radio. Answered by browser-dependencies,
   * which owns the transport error types. Absent: every throw is unreadable. */
  isRefusal?(error: unknown): boolean;
  /** Persists TOT and owns canonical projection invalidation on failure. */
  setTot(configuredSeconds: number | null): Promise<void>;
  /** Browser-only presentation clock; never a TX or transport authority. */
  onPresentationTick?(handler: () => void): () => void;
  /** Server-authority invalidation signal; browser transport seam only. */
  onAuthorityChanged?(handler: () => void): () => void;
  /** Monotonic revision of the last canonical snapshot the store applied. */
  snapshotRevision?(): number;
  /** MOR-6705: documents applied from this page's own requests — never
   * from server events. Absent in unit fakes, which keep today's behaviour. */
  ownReadRevision?(): number;
  startAudio(): Promise<string | null>;
  stopLocalAudio(options?: { automatic?: boolean }): void;
  onAudioDied(handler: () => void): () => void;
}

/** Cleanup fence for the ON cycle a superseding server RX snapshot may end. */
type OnCycle = { pending: true } | { cycle: number } | null;

// MOR-5766: a stop with no answer inside this long feeds the failed line.
// Local answers take under 50 ms, remote ones up to about a second.
const STOP_SETTLE_MS = 2000;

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
  // MOR-5766: this page's own hold was stopped but not confirmed, so its
  // end re-sends `ptt_off` (session-owned; never ends a foreign hold).
  #holdStopUnconfirmed = false;
  // MOR-5766: generations of this page's own key attempts a stop of this
  // page overtook on the way out — only an overtaken attempt gets the
  // late extra stop; anything else the server owns.
  #overtakenTransmits = new Set<number>();
  // MOR-5766: the stop generation that armed the latch debt, so an older
  // stop's answer never clears a newer press's debt.
  #latchStopGeneration: number | null = null;
  #stopTimers = new Set<ReturnType<typeof setTimeout>>();
  #onCycle: OnCycle = null;
  #onCycleSerial = 0;
  #audioPreparation: Promise<boolean> | null = null;
  #audioNeedsCleanup = false;
  #forceOffInFlight: Promise<void> | null = null;
  // MOR-5766: generations of this page's own `transmit_on` attempts with no
  // answer yet. One flag hid a newer attempt behind an older one's answer.
  #transmitInFlight = new Set<number>();
  // MOR-5766: this page's own key attempts with no answer yet, and whether
  // an attempt that settled while a newer one was still unanswered may have
  // keyed. An older answer never ends a newer attempt's claim.
  #keysInFlight = 0;
  #keysSettledUncertain = false;
  #disposed = false;
  #offAudioDied: () => void;
  #offPresentationTick: () => void;
  #offAuthorityChanged: () => void;

  constructor(private readonly dependencies: ManagedTxDependencies) {
    this.#state = dependencies.snapshot();
    this.#offAudioDied = dependencies.onAudioDied(() => { void this.forceOff({ automatic: true, ownOnly: true }); });
    this.#offPresentationTick = dependencies.onPresentationTick?.(() => this.#publish()) ?? (() => {});
    // The event document is already in the store when this fires, so publish
    // it at once; the refetch that follows only confirms it.
    this.#offAuthorityChanged = dependencies.onAuthorityChanged?.(() => { this.#publish(); void this.refresh(); })
      ?? (() => {});
  }

  snapshot(): ManagedTxState { return this.#state; }

  /** From the press on, before any key is sent, until nothing is keyed or owed. */
  transmissionInPlay(): boolean {
    return this.#flow !== 'idle' || this.dependencies.snapshot().txRisk !== 'none';
  }

  subscribe(listener: (state: ManagedTxState) => void): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  async refresh(): Promise<void> {
    const onCycle = this.#onCycle;
    const revision = this.dependencies.snapshotRevision?.() ?? null;
    // MOR-6705: an event document is not this page's readback — it can
    // predate the key or stop and its trigger refetch supersedes the
    // in-flight GET — so only a document applied from this refresh's own
    // request may settle unconfirmed-stop debts or end an ON cycle below.
    const ownRevision = this.dependencies.ownReadRevision?.() ?? null;
    // A read that started before this page's own press or stop must not
    // clear that press's unconfirmed-stop debt when it answers late: the
    // stop may still be unanswered while the finger is already off (MOR-5766).
    const generation = this.#generation;
    try { await this.dependencies.refresh(); } catch { this.dependencies.invalidate(); }
    this.#publish();
    // Without the own-read revision (unit fakes) every applied document
    // counts, exactly as before.
    const ownReadAdvanced = ownRevision === null
      || (this.dependencies.ownReadRevision?.() ?? ownRevision) > ownRevision;
    // A debt kept a moment longer is harmless; the next refresh clears it.
    // While this page's own key is still unanswered a receive confirms
    // nothing — the key may arrive after the read — so the debts stay
    // until the last key settles (MOR-5766).
    if (generation === this.#generation && this.#keysInFlight === 0 && ownReadAdvanced) {
      if (this.#state.fresh && this.#state.intent !== 'latched') {
        this.#latchStopUnconfirmed = false;
        this.#latchStopGeneration = null;
      }
      // A fresh document that no longer shows a held PTT confirms the hold's
      // stop; a stale one, or one still showing the hold, keeps the debt.
      if (this.#state.fresh && this.#state.intent !== 'momentary') this.#holdStopUnconfirmed = false;
    }
    if (
      onCycle !== null && 'cycle' in onCycle && onCycle === this.#onCycle
      && this.#flow !== 'idle'
      && (revision === null || (this.dependencies.snapshotRevision?.() ?? revision) > revision)
      && ownReadAdvanced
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
    // The release of a stop press repeats a stop not confirmed yet, silently
    // (MOR-6352); a hold ending while a late latch is owed sends its first stop (MOR-5766).
    if (this.#stopPress && this.#latchStopUnconfirmed) void this.forceOff({ repeat: true });
    else if (!this.#stopPress && this.#flow === 'ptt' && this.#latchStopUnconfirmed) void this.forceOff();
    ++this.#generation;
    this.#flow = 'idle';
    this.#stopPress = false;
    // The hold's end still sends `ptt_off` while its stop is unconfirmed.
    const stopOwed = this.#pttAttempted || this.#holdStopUnconfirmed;
    this.#pttAttempted = false;
    this.#holdStopUnconfirmed = false;
    this.#onCycle = null;
    // MOR-3753: a user release/cancel acknowledges a latched failure; an
    // automatic release (releaseSession, gesture teardown) preserves it.
    if (!options.automatic) setTxError(false);
    this.#stopAudio({ automatic: options.automatic === true });
    try {
      if (stopOwed) await this.dependencies.sendPtt('ptt_off');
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

  async forceOff(options: { automatic?: boolean; repeat?: boolean; ownOnly?: boolean } = {}): Promise<void> {
    // MOR-5766: every UNKEY press by the user sends its own `force_off`.
    // Only an automatic stop — or the silent repeat of the press already
    // reported — may join a request already on its way.
    const joinable = options.automatic === true || options.repeat === true;
    if (joinable && this.#forceOffInFlight !== null && this.#flow === 'idle' && !this.#hasOwnLatch()) {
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

  async #forceOff(options: { automatic?: boolean; repeat?: boolean; ownOnly?: boolean }): Promise<void> {
    const automatic = options.automatic === true;
    const repeat = options.repeat === true;
    // Read before the increment below: the latch check compares generations.
    const ownLatch = this.#hasOwnLatch();
    const ownTxActive = this.#flow !== 'idle' || ownLatch;
    // MOR-6458: `force_off` ends anybody's transmission, so a stop nobody
    // pressed (`ownOnly`) sends it for this page's own lock only: its hold
    // gets the owner-checked `ptt_off`, and with neither nothing is sent.
    const operation = options.ownOnly !== true || ownLatch ? 'force_off'
      : this.#pttAttempted || this.#holdStopUnconfirmed ? 'ptt_off' : null;
    // Every hold end counts: a stop of this page's own hold arms the debt.
    if (this.#flow === 'ptt' || this.#pttAttempted) this.#holdStopUnconfirmed = true;
    const generation = ++this.#generation;
    const latch = this.#latchGeneration;
    // A stop sent while this page's own keys are still on their way
    // overtakes every unanswered attempt — mark each one, so only an
    // overtaken attempt gets the late extra stop.
    for (const inFlight of this.#transmitInFlight) this.#overtakenTransmits.add(inFlight);
    // The debt moves to this stop, even an automatic one, so an older
    // stop's answer never clears a newer press's debt (MOR-5766).
    if (ownLatch) {
      this.#latchStopGeneration = generation;
      if (!automatic) this.#latchStopUnconfirmed = true;
    }
    this.#flow = 'idle';
    this.#pttAttempted = false;
    this.#onCycle = null;
    let stopped = false;
    let failure: unknown;
    let reported = false;
    // A stop with no answer inside the bound feeds the same failed line;
    // the request itself is left alone, so a late answer still settles.
    const timer = setTimeout(() => {
      this.#stopTimers.delete(timer);
      if (this.#disposed) return;
      reported = true;
      this.dependencies.invalidate();
      if (!repeat && (!automatic || ownTxActive)) this.dependencies.onStopFailed?.(failure);
      this.#publish();
    }, STOP_SETTLE_MS);
    this.#stopTimers.add(timer);
    try {
      if (operation === null || await (operation === 'ptt_off'
        ? this.dependencies.sendPtt(operation) : this.dependencies.submit(operation)) === 'accepted') {
        stopped = true;
        // An old answer clears only the debt its own generation armed.
        if (latch === this.#latchGeneration
          && (this.#latchStopGeneration === null || this.#latchStopGeneration <= generation)) {
          this.#latchStopUnconfirmed = false;
          this.#latchStopGeneration = null;
        }
        // While this page's own key is still unanswered the acceptance
        // confirms nothing — the key may arrive after the stop (MOR-5766):
        // the debt stays for a later stop's answer, the lifting finger,
        // or the next ordinary read.
        if (generation === this.#generation && this.#keysInFlight === 0) this.#holdStopUnconfirmed = false;
      }
    }
    catch (error) { failure = error; this.dependencies.invalidate(); }
    finally {
      clearTimeout(timer);
      this.#stopTimers.delete(timer);
      if (!automatic) setTxError(false);
      if (generation === this.#generation) this.#stopAudio({ automatic });
      this.#publish();
    }
    if (!stopped && !reported && !repeat && !this.#disposed && (!automatic || ownTxActive)) {
      this.dependencies.onStopFailed?.(failure);
    }
    // A failed stop of this page's own transmission re-reads the server:
    // when the radio did stop after all, the debt ends here instead of
    // turning the next press into a redundant stop. With the radio still
    // keyed the fresh document keeps the debt, so the next press stops
    // again (MOR-5766). A failed foreign stop re-reads nothing.
    if (!stopped && !this.#disposed && ownTxActive) void this.refresh();
  }

  async releaseSession(): Promise<void> {
    this.#stopPress = false;
    this.#latchStopUnconfirmed = false;
    this.#latchStopGeneration = null;
    this.#overtakenTransmits.clear();
    // The hold debt survives into the `pttOff` below, which consumes it.
    // A stop of the hold already went idle, so the debt is the only trace.
    if (this.#flow === 'ptt' || this.#pttAttempted || this.#holdStopUnconfirmed) await Promise.race([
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
    this.#latchStopGeneration = null;
    this.#overtakenTransmits.clear();
    this.#holdStopUnconfirmed = false;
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
    // Only THIS start matters: an older attempt still on its way must not
    // keep a new start alive past a radio outage (MOR-6111). For a hold the
    // question is whether its own `ptt_on` was sent.
    if (this.#flow === 'transmit') {
      if (this.#transmitInFlight.has(this.#generation)) return;
    } else if (this.#pttAttempted) return;
    // The session stays alive: a late `transmit_on` from before still gets
    // its stop, so only the unsent start is dropped — never the overtaken
    // marks or the unconfirmed-stop debts. The attempt flag is reset as
    // `abandonSession` does, or the next latch would send `ptt_off` for an
    // attempt that never went out (mor6111-press-link-drop-followup).
    const operation = this.#flow === 'transmit' ? 'transmit_on' : 'ptt_on';
    ++this.#generation;
    this.#flow = 'idle';
    this.#pttAttempted = false;
    this.#onCycle = null;
    this.#stopAudio();
    this.invalidate();
    this.dependencies.onRadioLinkRefusal?.(operation);
  }

  dispose(): void {
    this.#disposed = true;
    ++this.#generation;
    for (const timer of this.#stopTimers) clearTimeout(timer);
    this.#stopTimers.clear();
    this.#holdStopUnconfirmed = false;
    this.#offAuthorityChanged();
    this.#offAudioDied();
    this.#offPresentationTick();
    this.#listeners.clear();
    this.#flow = 'idle';
    this.#stopPress = false;
    this.#latchStopUnconfirmed = false;
    this.#latchStopGeneration = null;
    this.#overtakenTransmits.clear();
    this.#pttAttempted = false;
    this.#onCycle = null;
    this.#stopAudio();
  }

  async #sendPttOn(generation: number): Promise<void> {
    if (!await this.#prepareAudio()) return;
    if (generation !== this.#generation || this.#flow !== 'ptt') return;
    this.#pttAttempted = true;
    // The key is sent now — stale data read uncertain until the answer.
    // Arm before awaiting, so the claim covers the whole flight.
    this.#armKeyClaim();
    let outcome: Outcome;
    let failure: unknown;
    try { outcome = await this.dependencies.sendPtt('ptt_on'); }
    catch (error) { outcome = 'rejected'; failure = error; }
    // The claim settles with the answer even when a stop already moved
    // on: a refusal ends it, an unreadable failure keeps it — the radio
    // may still have keyed.
    this.#settleKeyClaim(outcome === 'accepted'
      || (failure !== undefined && this.dependencies.isRefusal?.(failure) !== true));
    if (generation !== this.#generation || this.#flow !== 'ptt') {
      this.#publish();
      return;
    }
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
    this.#transmitInFlight.add(generation);
    this.#latchGeneration = generation;
    // The key is sent now — arm the claim for the whole flight.
    this.#armKeyClaim();
    try { outcome = await this.dependencies.submit('transmit_on'); }
    catch (error) { outcome = 'rejected'; failure = error; }
    finally { this.#transmitInFlight.delete(generation); }
    // A refusal ends the claim; an unreadable failure keeps it — the radio
    // may still have keyed. A returned 'rejected' is always a refusal; a
    // throw only when the station's own code (or a local one) says so.
    const refused = outcome === 'rejected'
      && (failure === undefined || this.dependencies.isRefusal?.(failure) === true);
    // A transmit_on answered after a stop of this page overtook it may
    // still have latched (MOR-5766): unless refused, stop it once more —
    // silently and automatic — or, with a newer own press active, let that
    // press's end stop it. A refused attempt, and any attempt no stop of
    // this page overtook, sends nothing: the server owns its outcome.
    if (this.#overtakenTransmits.delete(generation)) {
      if (!refused) {
        // The late stop is this latch's own: mark it owed so the stop is
        // a new request that reports once, and a later press stops it. The
        // last key's settle re-reads nothing while it may have keyed, so
        // settling first changes nothing else.
        this.#settleKeyClaim(true);
        this.#latchStopUnconfirmed = true;
        // Read anew: the compiler still holds the value from before the await.
        const flow = this.#flow as 'idle' | 'ptt' | 'transmit';
        if (flow === 'idle') void this.forceOff({ automatic: true });
        else this.#latchStopGeneration = this.#generation;
      } else {
        this.#settleKeyClaim(false);
      }
      this.#publish();
      return;
    }
    if (generation !== this.#generation || this.#flow !== 'transmit') {
      this.#settleKeyClaim(!refused);
      this.#publish();
      return;
    }
    if (outcome === 'accepted') {
      this.#latchStopUnconfirmed = false;
      this.#latchStopGeneration = null;
      this.#settleKeyClaim(true);
      this.#completeOnCycle();
    } else {
      this.#onCycle = null;
      this.#flow = 'idle';
      this.#stopAudio();
      this.#settleKeyClaim(!refused);
      if (failure !== undefined) this.dependencies.invalidate();
      this.dependencies.onLatchRefusal?.(failure);
    }
    this.#publish();
  }

  /** Arms the page's key claim for one attempt with no answer yet. */
  #armKeyClaim(): void {
    this.#keysInFlight += 1;
    this.dependencies.noteKeySent?.();
  }

  /**
   * Settles one own key. While a newer attempt is still unanswered only
   * remember whether this one may have keyed; the claim ends with the last
   * answer — answered when any of them may have keyed, refused otherwise.
   * Late answers after release, abandon or dispose still settle once:
   * nothing there resets the count but a settle.
   */
  #settleKeyClaim(mayHaveKeyed: boolean): void {
    if (this.#keysInFlight > 0) this.#keysInFlight -= 1;
    if (this.#keysInFlight > 0) {
      if (mayHaveKeyed) this.#keysSettledUncertain = true;
      return;
    }
    this.#keysInFlight = 0;
    const uncertain = mayHaveKeyed || this.#keysSettledUncertain;
    this.#keysSettledUncertain = false;
    if (uncertain) this.dependencies.noteKeyAnswered?.();
    else this.dependencies.clearKeyClaim?.();
    // A refused last key leaves a stop debt with no later answer to clear
    // it: the next press would stop instead of keying. Re-read once — with
    // no key unanswered a receive now truthfully ends the debt (MOR-5766).
    // A key that may have keyed keeps its claim and ends no debt: the read
    // would only repeat the pre-key receive while the key may still land.
    if (!uncertain && !this.#disposed
      && (this.#latchStopUnconfirmed || this.#holdStopUnconfirmed)) {
      void this.refresh();
    }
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

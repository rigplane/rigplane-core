import { writable } from 'svelte/store';
import type { Readable } from 'svelte/store';
import { ingressScopeFrame, parseScopeGranted, scopeGrantedGeometry, scopeMatchesSubscription, scopeSlotKey, SCOPE_FRAME_SILENCE_MS } from './adapters/scope-adapter';
import type { ScopeIngressResult } from './adapters/scope-adapter';
import type { ScopeGranted, ScopeSubscription } from './scope-view';
import type { CurrentScopeContext, ScopeFrame, ScopeFreshness, ScopeGeometry, ScopeParseError } from './scope-frame';

export interface ScopeMessageSource {
  subscribe(sink: (buffer: ArrayBuffer) => void): () => void;
  close(): void;
}

export type ScopePanoramaState =
  | Readonly<{ phase: 'live' | 'stalled' }>
  | Readonly<{ phase: 'waiting'; geometry: ScopeGeometry }>;

const SCOPE_PANORAMA_STALL_MS = 3_000;

/**
 * MOR-5509 S1 (design 3.7): a frame from a newer sender that this client
 * cannot read — a flag, source kind or malformed extension — is dropped
 * and the live trace stays.
 */
const NEWER_SENDER_PARSE_REASONS: ReadonlySet<ScopeParseError> = new Set(['flags', 'source', 'extension']);

/**
 * One shared stream per source: pixels reach renderers through `subscribe`
 * (non-reactive), while `geometry` publishes qualified display facts and
 * the grant/error stores publish subscription negotiation state.
 */
export class ScopeStream {
  readonly geometry: Readable<ScopeGeometry | null>;
  get kind(): ScopeFrame['source'] { return this.context.source; }
  get sourceId(): string { return this.subscriptionValue?.sourceId ?? this.context.sourceId; }
  private readonly grantedStore = writable<ScopeGranted | null>(null);
  private readonly errorStore = writable<string | null>(null);
  readonly granted: Readable<ScopeGranted | null> = { subscribe: this.grantedStore.subscribe };
  readonly error: Readable<string | null> = { subscribe: this.errorStore.subscribe };
  private subscriptionValue: ScopeSubscription | null = null;
  private subscriptionKey: string | null = null;
  private retryNeeded = false;
  private readonly attemptedFacts = new Map<string, string>();
  private subscriptionsValue: readonly ScopeSubscription[] = [];
  private surfaces = new Map<symbol, ScopeSubscription>();
  /** MOR-4534: mounted surfaces that have not sent a request yet, by key. */
  private readonly claims = new Map<symbol, string>();
  /**
   * MOR-4534: requests of surfaces that left during a presentation swap. They
   * stay in the demand until a surface on the same key sends its own request,
   * so the wire re-subscribes instead of unsubscribing and the server never
   * sees zero subscribers. Kept only while the swap holds or a claim waits.
   */
  private readonly departed = new Map<symbol, ScopeSubscription>();
  private swapHolds = 0;
  /** MOR-4534: the newest follow request sent per key, with the session it was sent in. */
  private readonly followRequests = new Map<string, { epoch: number; spanHz: number; requestSeq: number }>();
  private readonly geometryStore = writable<ScopeGeometry | null>(null);
  private geometryValue: ScopeGeometry | null = null;
  private readonly frames = new Map<string, { frame: ScopeFrame; geometry: ScopeGeometry; receivedAt?: number }>();
  private readonly panoramaStates = new Map<string, ScopePanoramaState>();
  private readonly panoramaStore = writable<ReadonlyMap<string, ScopePanoramaState>>(new Map());
  readonly panorama: Readable<ReadonlyMap<string, ScopePanoramaState>> = { subscribe: this.panoramaStore.subscribe };
  private readonly sinks = new Map<number, (frame: ScopeFrame, slotKey: string) => void>();
  private nextSinkId = 0;
  private detach: (() => void) | null = null;
  private geometryKey: string | null = null;
  private context: CurrentScopeContext;
  private slotFilter: string | null = null;
  private accepted = 0;
  private geometryAccepted = 0;
  private disposed = false;
  private extensionWarningLogged = false;

  constructor(
    private readonly source: ScopeMessageSource,
    context: CurrentScopeContext,
    private readonly ownership: 'owned' | 'borrowed',
    private readonly malformed?: (reason: ScopeParseError) => void,
    private readonly publishSubscription?: (subscription: ScopeSubscription | null, previous: ScopeSubscription | null, refresh?: boolean) => void,
  ) {
    this.geometry = { subscribe: this.geometryStore.subscribe };
    this.context = { ...context };
    this.resume();
  }

  get subscription(): ScopeSubscription | null { return this.subscriptionValue; }

  updateSurfaceSubscription(token: symbol, subscription: ScopeSubscription, retry = true, revision?: string): boolean {
    this.claims.delete(token);
    this.surfaces.set(token, subscription);
    this.pruneDeparted();
    return this.publishSurfaceDemand(retry, revision);
  }

  removeSurfaceSubscription(token: symbol): void {
    const request = this.surfaces.get(token);
    this.surfaces.delete(token);
    this.claims.delete(token);
    if (request && this.swapHolds > 0) this.departed.set(token, request);
    this.pruneDeparted();
    this.publishSurfaceDemand(false);
  }

  /**
   * MOR-4534: the follow context a surface mounting on this key continues: the
   * newest follow request sent for it (its width, and its requestSeq while the
   * session it was sent in is still current, else 0). It never comes from frames.
   */
  followContext(receiver: number | null): { spanHz: number; requestSeq: number } | null {
    const sent = this.followRequests.get(`${this.sourceId}:${this.kind === 'radio' ? receiver : null}`);
    if (sent === undefined) return null;
    const current = sent.epoch > 0 && sent.epoch === this.context.epoch;
    return { spanHz: sent.spanHz, requestSeq: current ? sent.requestSeq : 0 };
  }

  private recordFollowRequest(request: ScopeSubscription): void {
    if (!('follow' in request.view) || request.requestSeq === undefined) return;
    const key = `${request.sourceId}:${request.receiver}`;
    const epoch = this.context.epoch;
    const prior = this.followRequests.get(key);
    if (prior !== undefined && prior.epoch === epoch && prior.requestSeq > request.requestSeq) return;
    this.followRequests.set(key, { epoch, spanHz: request.view.spanHz, requestSeq: request.requestSeq });
  }

  /** MOR-4534: a mounted surface will send a request for this key once it is measured. */
  claimSurface(token: symbol, sourceId: string, receiver: number | null): void {
    if (!this.surfaces.has(token)) this.claims.set(token, `${sourceId}:${receiver}`);
  }

  /**
   * MOR-4534: held across a presentation swap, so a surface the outgoing
   * presentation releases keeps its request until the incoming one sends its own.
   */
  holdSurfaces(): () => void {
    this.swapHolds += 1;
    return () => {
      this.swapHolds -= 1;
      this.pruneDeparted();
      this.publishSurfaceDemand(false);
    };
  }

  private pruneDeparted(): void {
    const claimed = new Set(this.claims.values());
    const requested = new Set([...this.surfaces.values()].map(request => `${request.sourceId}:${request.receiver}`));
    for (const [token, request] of this.departed) {
      const key = `${request.sourceId}:${request.receiver}`;
      if (requested.has(key) || (this.swapHolds === 0 && !claimed.has(key))) this.departed.delete(token);
    }
  }

  get subscriptions(): readonly ScopeSubscription[] { return this.subscriptionsValue; }

  private publishSurfaceDemand(retry = true, revision?: string): boolean {
    const groups = new Map<string, ScopeSubscription[]>();
    for (const request of [...this.surfaces.values(), ...this.departed.values()]) {
      const key = `${request.sourceId}:${request.receiver}`;
      const group = groups.get(key) ?? []; group.push(request); groups.set(key, group);
    }
    const next: ScopeSubscription[] = [];
    for (const requests of groups.values()) {
      const visible = requests.filter(request => request.maxFps > 0);
      const candidates = visible.length > 0 ? visible : requests;
      const selected = candidates.reduce((current, request) => request.width >= current.width ? request : current);
      next.push({ ...selected, width: Math.max(...candidates.map(request => request.width)),
        maxFps: Math.max(...candidates.map(request => request.maxFps)) });
    }
    return this.applySubscriptions(next, retry, revision);
  }

  setSubscription(subscription: ScopeSubscription): void {
    if (this.disposed || subscription.width < 1) return;
    this.applySubscriptions([subscription]);
  }

  private applySubscriptions(next: readonly ScopeSubscription[], retry = true, revision?: string): boolean {
    const key = JSON.stringify(next);
    if (key === this.subscriptionKey) {
      const changedFacts = next.filter(request => retry && this.retryNeeded
        && (revision === undefined || this.attemptedFacts.get(`${request.sourceId}:${request.receiver}`) !== revision));
      if (changedFacts.length > 0) {
        this.retryNeeded = false;
        this.errorStore.set(null);
        for (const request of changedFacts) {
          if (revision !== undefined) this.attemptedFacts.set(`${request.sourceId}:${request.receiver}`, revision);
          this.publishSubscription?.(request, request, true);
        }
        return true;
      }
      return false;
    }
    this.retryNeeded = false;
    const previous = this.subscriptionsValue;
    // A grant acknowledges the preceding intent until the changed request
    // receives its own response; keep its pixels, but retire that acknowledgment.
    this.grantedStore.set(null);
    this.subscriptionKey = key;
    this.subscriptionsValue = next.map(request => ({ ...request, view: { ...request.view } }));
    this.subscriptionValue = this.subscriptionsValue[0] ?? null;
    const selected = this.subscriptionValue;
    const priorSelected = previous[0];
    if (priorSelected?.sourceId !== selected?.sourceId || priorSelected?.receiver !== selected?.receiver) {
      const firstMatchingRequest = priorSelected === undefined && selected !== undefined
        && this.geometryValue !== null && scopeMatchesSubscription(this.geometryValue, selected);
      if (!firstMatchingRequest) this.reset();
    }
    this.errorStore.set(null);
    for (const old of previous) {
      if (!next.some(request => request.sourceId === old.sourceId && request.receiver === old.receiver)) {
        const slot = scopeSlotKey(old.sourceId, old.receiver);
        this.frames.delete(slot);
        if (this.panoramaStates.delete(slot)) this.publishPanorama();
        this.attemptedFacts.delete(`${old.sourceId}:${old.receiver}`);
        this.publishSubscription?.(null, old);
      }
    }
    for (const request of this.subscriptionsValue) {
      this.recordFollowRequest(request);
      const old = previous.find(prior => prior.sourceId === request.sourceId && prior.receiver === request.receiver) ?? null;
      // Shown again after a pause: the pixels from before it are history until a new frame arrives.
      if (old?.maxFps === 0 && request.maxFps > 0 && this.geometryValue !== null
        && scopeMatchesSubscription(this.geometryValue, request)) this.setFreshness('stale');
      if (JSON.stringify(old) !== JSON.stringify(request)) {
        if (revision !== undefined) this.attemptedFacts.set(`${request.sourceId}:${request.receiver}`, revision);
        this.publishSubscription?.(request, old);
      }
    }
    return true;
  }

  private matchingSubscription(facts: { readonly sourceId: string; readonly receiver: number | null }): ScopeSubscription | null {
    return this.subscriptionsValue.find(request => scopeMatchesSubscription(facts, request)) ?? null;
  }

  private showsGrantedPicture(granted: ScopeGranted): boolean {
    const shown = this.geometryValue;
    return shown !== null && shown.hasPixels && shown.freshness === 'fresh'
      && shown.sourceId === granted.sourceId && shown.receiver === granted.receiver && shown.width === granted.width
      && shown.view.startHz === granted.view.startHz && shown.view.endHz === granted.view.endHz;
  }

  handleMessage(message: unknown): void {
    if (this.disposed) return;
    const granted = parseScopeGranted(message);
    if (granted && (this.subscriptionKey === null || this.matchingSubscription(granted))) {
      this.grantedStore.set(granted); this.errorStore.set(null);
      const selected = this.slotFilter === null || this.slotFilter === `${granted.sourceId}:${granted.receiver === null ? '*' : granted.receiver}`;
      // Grants and pixels can travel on separate channels, so the grant of the
      // picture already on screen can arrive after it. That picture stays current.
      if (selected && this.matchingSubscription(granted)?.maxFps !== 0 && !this.showsGrantedPicture(granted)) {
        this.publishGeometry(scopeGrantedGeometry(granted, this.context));
      }
    } else if (message && typeof message === 'object' && 'type' in message && message.type === 'error'
      && 'message' in message && typeof message.message === 'string') {
      // A rejected update leaves the server's previous subscription running.
      if (this.frames.size === 0) this.reset();
      this.retryNeeded = true; this.errorStore.set(message.message);
    }
  }

  setSource(source: ScopeFrame['source'], sourceId: string): void {
    if (this.context.source === source && this.context.sourceId === sourceId) return;
    const previousSourceId = this.context.sourceId;
    if (this.slotFilter !== null) this.slotFilter = source === 'radio'
      ? `${sourceId}${this.slotFilter.slice(previousSourceId.length)}` : `${sourceId}:*`;
    this.clearMode();
    this.context = { ...this.context, source, sourceId };
    if (this.surfaces.size > 0) {
      for (const [token, request] of this.surfaces) this.surfaces.set(token, { ...request, sourceId,
        receiver: source === 'radio' ? request.receiver : null });
      this.publishSurfaceDemand();
    } else if (this.subscriptionValue) this.setSubscription({ ...this.subscriptionValue, sourceId,
      receiver: source === 'radio' ? this.subscriptionValue.receiver : null });
    else this.reset();
  }

  clearMode(): void {
    const { source, sourceId, epoch } = this.context;
    this.context = { source, sourceId, epoch };
    this.reset();
  }

  setMode(mode: number): void {
    // Native radio scope modes do not describe an IQ/audio producer's free View.
    if (this.disposed || this.context.source !== 'radio' || this.context.mode === mode) return;
    this.context = { ...this.context, mode };
    if (this.geometryValue) this.publishGeometry({ ...this.geometryValue, mode });
  }

  resume(): void {
    if (this.disposed || this.detach) return;
    this.detach = this.source.subscribe((buffer) => {
      if (this.disposed) return;
      this.ingress(ingressScopeFrame(buffer, this.context));
    });
  }

  /** The controller's one binary ingress routes already-qualified frames here. */
  ingress(ingressed: ScopeIngressResult, receivedAt?: number): void {
    if (this.disposed || this.detach === null) return;
    if (!ingressed.ok) {
      if (ingressed.reason === 'extension' && !this.extensionWarningLogged) {
        this.extensionWarningLogged = true;
        console.warn('Scope stream skipped an invalid extension');
      }
      if (NEWER_SENDER_PARSE_REASONS.has(ingressed.reason)) return;
      this.reset(); this.malformed?.(ingressed.reason); return;
    }
    const subscription = this.matchingSubscription(ingressed.geometry);
    if ((this.subscriptionKey !== null && subscription === null) || subscription?.maxFps === 0) return;
    this.accept({ ...ingressed, geometry: { ...ingressed.geometry, mode: this.context.mode ?? 0 } }, receivedAt);
  }

  pause(): void {
    const detach = this.detach; this.detach = null;
    try { detach?.(); } finally { this.reset(); }
  }

  get selectedSlot(): string | null { return this.geometryKey; }
  get sessionEpoch(): number { return this.context.epoch; }

  latest(slotKey: string): ScopeFrame | null {
    return this.frames.get(slotKey)?.frame ?? null;
  }

  subscribe(sink: (frame: ScopeFrame, slotKey: string) => void): () => void {
    const id = this.nextSinkId++;
    if (!this.disposed) this.sinks.set(id, sink);
    return () => { this.sinks.delete(id); };
  }

  /** Wait for one new selected geometry receipt without replaying the shared cache. */
  subscribeNextGeometry(afterReceipt: number, sink: (geometry: ScopeGeometry) => void): () => void {
    let unsubscribe = () => {};
    unsubscribe = this.subscribe((_frame, slotKey) => {
      const geometry = this.geometryValue;
      if (this.geometryAccepted <= afterReceipt || slotKey !== this.geometryKey || geometry?.freshness !== 'fresh') return;
      unsubscribe();
      sink(geometry);
    });
    return unsubscribe;
  }

  /** Frames of the bound slot publish geometry; `null` accepts every slot (unknown authority). */
  setSlotFilter(key: string | null): void {
    if (!this.disposed && this.slotFilter !== key) { this.slotFilter = key; this.reset(); }
  }

  /** Monotonic count of all accepted frames for diagnostics and sink delivery. */
  get receipt(): number {
    return this.accepted;
  }

  /** Last accepted ID for valid selected geometry; preserved across evidence boundaries. */
  get geometryReceipt(): number { return this.geometryAccepted; }

  get lastFrameHasPixels(): boolean {
    return this.geometryKey !== null && Boolean(this.latest(this.geometryKey)?.pixels?.length);
  }

  /** A transport-session change retires cached receipts; wire epochs remain producer-owned. */
  setSessionEpoch(epoch: number): void {
    if (this.disposed) return;
    if (this.context.epoch === epoch) return;
    this.context = { ...this.context, epoch };
    this.reset();
  }

  reset(): void {
    if (this.disposed) return;
    this.frames.clear();
    this.grantedStore.set(null);
    this.geometryKey = null;
    this.publishGeometry(null);
    this.clearPanorama();
  }

  /** Project slot liveness and return the next deadline for the controller's shared clock. */
  updateLiveness(now: number): number {
    let deadline = Infinity;
    let changed = false;
    for (const [slot, { geometry, receivedAt }] of this.frames) {
      if (receivedAt === undefined) continue;
      const age = now - receivedAt;
      if (Number.isFinite(age) && age >= 0 && age < SCOPE_FRAME_SILENCE_MS) {
        deadline = Math.min(deadline, receivedAt + SCOPE_FRAME_SILENCE_MS);
        continue;
      }
      if (slot === this.geometryKey) this.setFreshness('stale');
      if (Number.isFinite(age) && age >= 0 && age < SCOPE_PANORAMA_STALL_MS) {
        deadline = Math.min(deadline, receivedAt + SCOPE_PANORAMA_STALL_MS);
        if (this.panoramaStates.get(slot)?.phase === 'waiting') continue;
        this.panoramaStates.set(slot, { phase: 'waiting', geometry: { ...geometry, freshness: 'stale' } });
      } else {
        this.frames.delete(slot);
        this.panoramaStates.set(slot, { phase: 'stalled' });
      }
      changed = true;
    }
    if (changed) this.publishPanorama();
    return deadline;
  }

  /** The host liveness clock supplies stale transitions; no frame schedules a timer. */
  setFreshness(freshness: ScopeFreshness): void {
    if (!this.disposed && this.geometryValue && this.geometryValue.freshness !== freshness) {
      this.publishGeometry({ ...this.geometryValue, freshness });
    }
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.sinks.clear();
    this.attemptedFacts.clear();
    this.frames.clear();
    try { this.detach?.(); this.detach = null; }
    finally {
      try { if (this.ownership === 'owned') this.source.close(); }
      finally { this.publishGeometry(null); this.clearPanorama(); }
    }
  }

  private accept(ingressed: { frame: ScopeFrame; geometry: ScopeGeometry; slotKey: string }, receivedAt?: number): void {
    const { frame, geometry, slotKey } = ingressed;
    this.accepted += 1;
    this.frames.set(slotKey, { frame, geometry, receivedAt });
    if (Number.isSafeInteger(this.context.epoch) && this.context.epoch > 0
      && (this.slotFilter === null || this.slotFilter === slotKey)) {
      this.geometryAccepted = this.accepted;
      this.geometryKey = slotKey;
      const current = this.geometryValue;
      if (!current || current.source !== geometry.source || current.sourceId !== geometry.sourceId
        || current.receiver !== geometry.receiver || current.mode !== geometry.mode || current.width !== geometry.width
        || current.view.startHz !== geometry.view.startHz
        || current.view.endHz !== geometry.view.endHz
        || current.coverage.startHz !== geometry.coverage.startHz
        || current.coverage.endHz !== geometry.coverage.endHz
        || current.outOfRange !== geometry.outOfRange
        || current.hasPixels !== geometry.hasPixels || current.freshness !== 'fresh') {
        this.publishGeometry(geometry);
      }
    }
    if (this.panoramaStates.get(slotKey)?.phase !== 'live') {
      this.panoramaStates.set(slotKey, { phase: 'live' });
      this.publishPanorama();
    }
    for (const sink of [...this.sinks.values()]) {
      try { sink(frame, slotKey); } catch (error) { console.warn('Scope stream subscriber failed', error); }
    }
  }

  private publishGeometry(geometry: ScopeGeometry | null): void {
    this.geometryValue = geometry;
    this.geometryStore.set(geometry);
  }

  private clearPanorama(): void {
    if (this.panoramaStates.size === 0) return;
    this.panoramaStates.clear();
    this.publishPanorama();
  }

  private publishPanorama(): void {
    this.panoramaStore.set(new Map(this.panoramaStates));
  }
}

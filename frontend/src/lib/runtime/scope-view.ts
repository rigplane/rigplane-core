/** Source-independent display geometry. */
export interface View {
  readonly startHz: number;
  readonly endHz: number;
}

export type ScopeViewRequest = View | { readonly follow: 'vfo'; readonly spanHz: number };
export interface ScopeSubscription {
  readonly sourceId: string;
  readonly receiver: number | null;
  readonly view: ScopeViewRequest;
  readonly width: number;
  readonly maxFps: number;
  /** MOR-4532: the client's own request number, scoped to its connection; echoed, never interpreted. */
  readonly requestSeq?: number;
}

/** MOR-4532: whether the server still works on the request a grant accounts for. */
export type ScopeRequestState = 'pending' | 'settled';

export interface ScopeGranted {
  readonly type: 'granted';
  readonly sourceId: string;
  readonly receiver: number | null;
  readonly view: View;
  readonly coverage: View | null;
  readonly width: number;
  readonly fps: number;
  /** The highest request this grant accounts for (fast requests may fold). Present with requestState or not at all. */
  readonly requestSeq?: number;
  /** "settled" comes only from a grant; never derive it from scope controls or widths. */
  readonly requestState?: ScopeRequestState;
}

export type ScopeEnableRequest = Readonly<{ type: 'enable' }>;
export type ScopeEnableResult = Readonly<{
  type: 'enable_result';
  scopeOn: boolean;
  outputOn: boolean;
  enabled: boolean;
}>;

export function parseScopeEnable(message: unknown): ScopeEnableRequest | null {
  if (message === null || typeof message !== 'object' || Array.isArray(message)) return null;
  const value = message as Record<string, unknown>;
  return value.type === 'enable' ? { type: 'enable' } : null;
}

export function encodeScopeEnable(request: ScopeEnableRequest): ScopeEnableRequest {
  const document = parseScopeEnable(request);
  if (document === null) throw new Error('Invalid scope enable request');
  return document;
}

export function parseScopeEnableResult(message: unknown): ScopeEnableResult | null {
  if (message === null || typeof message !== 'object' || Array.isArray(message)) return null;
  const value = message as Record<string, unknown>;
  if (value.type !== 'enable_result' || typeof value.scopeOn !== 'boolean'
    || typeof value.outputOn !== 'boolean' || typeof value.enabled !== 'boolean') return null;
  return { type: 'enable_result', scopeOn: value.scopeOn, outputOn: value.outputOn, enabled: value.enabled };
}

export function encodeScopeEnableResult(result: ScopeEnableResult): ScopeEnableResult {
  const document = parseScopeEnableResult(result);
  if (document === null) throw new Error('Invalid scope enable result');
  return document;
}

export function viewCenterHz(view: View): number { return (view.startHz + view.endHz) / 2; }
export function viewSpanHz(view: View): number { return view.endHz - view.startHz; }

export interface ConfirmedFollowLegInput {
  /** FIX scope keeps the fixed window; every other mode follows the VFO. */
  readonly fixed: boolean;
  /** The radio's confirmed frequency (the spectrum authority's frequency). */
  readonly authorityFrequencyHz: number | null | undefined;
  /** The passband tuple's frequency — fallback while the authority is unobserved. */
  readonly displayFrequencyHz: number | null | undefined;
  readonly spanHz: number;
  readonly geometryView: View;
  /** A FIX crop or requested view that overrides the follow window. */
  readonly crop: View | null;
}

/**
 * The follow view's confirmed leg (MOR-4451): always centred on the radio's
 * CONFIRMED frequency — the spectrum authority's frequency, falling back to
 * the passband tuple's frequency only while the authority is unobserved.
 * The tuple deliberately holds the last proven frequency (stale/held for
 * seconds during a burst), so centring the view on it retargets the glide
 * backwards every time the pending leg clears.
 */
export function confirmedFollowLegView(input: ConfirmedFollowLegInput): View {
  const { fixed, authorityFrequencyHz, displayFrequencyHz, spanHz, geometryView, crop } = input;
  const confirmedHz = authorityFrequencyHz ?? displayFrequencyHz;
  return crop ?? (fixed || confirmedHz === null || confirmedHz === undefined
    ? geometryView
    : { startHz: confirmedHz - spanHz / 2, endHz: confirmedHz + spanHz / 2 });
}
export function panView(view: View, deltaHz: number, bounds?: View): View {
  if (!bounds) return { startHz: view.startHz + deltaHz, endHz: view.endHz + deltaHz };
  const span = Math.min(viewSpanHz(view), viewSpanHz(bounds));
  const startHz = Math.max(bounds.startHz, Math.min(bounds.endHz - span, view.startHz + deltaHz));
  return { startHz, endHz: startHz + span };
}
export function zoomView(view: View, factor: number): View {
  const halfSpan = viewSpanHz(view) * factor / 2;
  const center = viewCenterHz(view);
  return { startHz: center - halfSpan, endHz: center + halfSpan };
}

type Leg = 'confirmed' | 'pending' | 'tuningBurst' | 'gesture';
type Listener = (view: View) => void;

/** A Svelte-compatible readable store; setting a hidden leg does not notify. */
export function createScopeView(confirmed: View) {
  const legs: Record<Leg, View | null> = { confirmed, pending: null, tuningBurst: null, gesture: null };
  const listeners = new Set<Listener>();
  let current = confirmed;
  return {
    subscribe(listener: Listener): () => void {
      listeners.add(listener);
      listener(current);
      return () => listeners.delete(listener);
    },
    /** The confirmed leg — the base a gesture pans from. */
    get confirmed(): View { return legs.confirmed!; },
    set(leg: Leg, value: View | null): void {
      if (leg === 'confirmed' && value === null) return;
      legs[leg] = value;
      const next = legs.gesture ?? legs.tuningBurst ?? legs.pending ?? legs.confirmed!;
      if (next.startHz === current.startHz && next.endHz === current.endHz) return;
      current = next;
      for (const listener of listeners) listener(current);
    },
  };
}

export function scopeSubscription(input: {
  sourceId: string;
  receiver: number | null;
  view: ScopeViewRequest;
  width: number;
  visible: boolean;
  maxFps: number;
  requestSeq?: number;
}): ScopeSubscription {
  return {
    sourceId: input.sourceId,
    receiver: input.receiver,
    view: input.view,
    width: input.width,
    maxFps: input.visible && input.width > 0 ? input.maxFps : 0,
    ...(input.requestSeq === undefined ? {} : { requestSeq: input.requestSeq }),
  };
}

/** Publishes CanvasSurface facts through the shared v2 subscription owner. */
export function scopeSubscriptionSurface(_node: Element, initial: {
  stream: import('./scope-stream').ScopeStream | null;
  receiver: number | null;
  view: ScopeViewRequest;
  facts: import('../canvas/canvas-surface.svelte').CanvasSurfaceFacts | null;
  maxFps?: number;
  revision?: string;
  requestSeq?: number;
}) {
  let parameters = initial;
  const token = Symbol('scope surface');
  let disposed = false;
  let attempted = false;
  let attemptedRevision: string | undefined;
  let stopError = () => {};
  const publish = () => {
    if (disposed || parameters.stream === null) return;
    const facts = parameters.facts;
    if ((!facts || facts.backingW <= 0) && !attempted) return;
    const width = Math.max(1, Math.min(65535, facts?.backingW ?? 0));
    const stream = parameters.stream;
    const receiver = stream.kind === 'radio' ? parameters.receiver : null;
    // MOR-4534: an automatic radio follow surface (no requestSeq of its own)
    // is passive: requestSeq 0, the width of the newest follow request on its
    // key as context, so mounting it never writes a radio span.
    const passive = parameters.requestSeq === undefined && stream.kind === 'radio' && 'follow' in parameters.view;
    const context = passive ? stream.followContext(receiver) : null;
    const sent = stream.updateSurfaceSubscription(token, scopeSubscription({
      sourceId: stream.sourceId, receiver,
      view: context === null ? parameters.view : { follow: 'vfo', spanHz: context.spanHz },
      width, visible: facts?.visible === true && facts.backingW > 0,
      maxFps: parameters.maxFps ?? 20, requestSeq: passive ? 0 : parameters.requestSeq,
    }), !attempted || attemptedRevision !== parameters.revision, parameters.revision);
    if (sent) { attempted = true; attemptedRevision = parameters.revision; }
  };
  const watchError = () => parameters.stream?.error.subscribe(error => {
    if (error !== null && attempted && attemptedRevision !== parameters.revision) publish();
  }) ?? (() => {});
  const claim = () => parameters.stream?.claimSurface(token, parameters.stream.sourceId,
    parameters.stream.kind === 'radio' ? parameters.receiver : null);
  claim();
  publish();
  stopError = watchError();
  return {
    update(next: typeof initial) {
      const changed = next.stream !== parameters.stream;
      if (changed) { stopError(); parameters.stream?.removeSurfaceSubscription(token); attempted = false; }
      parameters = next;
      if (changed) claim();
      publish();
      if (changed) stopError = watchError();
    },
    destroy() {
      disposed = true; stopError();
      parameters.stream?.removeSurfaceSubscription(token);
    },
  };
}

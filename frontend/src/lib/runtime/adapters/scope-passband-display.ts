import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import {
  deriveIfShift, measuredPbtRawToHz, pbtRangeFromCaps,
} from '$lib/radio/filter-controls';
import { modeHasTwinPbt, relativeVfoIdentityUnknown, resolveFilterModeConfig } from '$lib/runtime/props/panel-props';
import { flattenBands } from '$lib/radio/band-plan';
import type { PassbandShift } from '$lib/radio/passband';
import type { ScopeGeometry } from '$lib/runtime/scope-frame';
import { qualifyDisplayObservation, qualifyRadioDisplayObservation } from './display-observation';
import { derivePresentationCapabilities, type ReceiverId } from './presentation-capabilities';
import { toSpectrumAuthority } from './scope-adapter';
import { isRadioOwnedWindowScope } from '../../../components/spectrum/spectrum-logic';

type Scalar = number | string | boolean;
type Observation = Readonly<{ value: Scalar; marker: number }>;
type Observations = Readonly<Record<string, Observation>>;
type Markers = Readonly<Record<string, number>>;
type SelectionObservation = Readonly<{ context: string; slot: 'A' | 'B'; marker: number }>;
export interface ScopePassbandTuple {
  readonly frequencyHz: number;
  readonly mode: string;
  readonly widthHz: number;
  /** Scalar shift readback, averaged for twin PBT. */
  readonly shiftHz: number;
  readonly shift: PassbandShift;
  readonly frameMode: number;
  readonly startHz: number;
  readonly endHz: number;
}
export type ScopePassbandDisplay =
  | Readonly<{ state: 'current' | 'stale'; tuple: ScopePassbandTuple; translated?: true }>
  | Readonly<{ state: 'unknown'; reason: string }>
  | Readonly<{ state: 'unsupported' }>;
type ActivePassband = Extract<ScopePassbandDisplay, { tuple: ScopePassbandTuple }>;
/** Diagnostic document emitted by SpectrumPanel and consumed by panorama probes. */
export interface ScopePassbandDiagnostics {
  tuneVisible: boolean;
  confirmed: boolean;
  freqHz: number | null;
  viewStartHz: number;
  viewEndHz: number;
  inView: boolean;
  proportional: boolean;
  mode: string | null;
  widthHz: number | null;
  shiftHz: number | null;
  tuple: boolean;
  tupleState: ScopePassbandDisplay['state'] | 'legacy' | 'unavailable';
  tupleFrameMode: number | null;
  tupleReason: string | null;
  tupleStale: boolean;
  passbandHz: number;
  spanPositive: boolean;
  overlay: boolean;
}

export interface ScopePassbandDisplayState {
  readonly display: ScopePassbandDisplay;
  readonly suspendedDisplay: ActivePassband | null;
  readonly identity: string | null;
  readonly bandlessIdentity: string | null;
  /** The candidate's windowless evidence context (MOR-4387): every identity
   *  leg EXCEPT frequency and the frame window. A window-only change (ZOOM
   *  preset regrant) with an unchanged context reseats the tuple instead of
   *  retiring it. */
  readonly context: string | null;
  readonly domain: string | null;
  readonly observations: Observations;
  readonly geometryPaths: readonly string[];
  readonly receipt: number;
  readonly floors: Readonly<{ domain: string | null; geometry: Markers; receipt: number }> | null;
  /** Keeps one hold-entry evidence floor pinned until fresh frequency recovery completes. */
  readonly frequencyHoldRecovery: boolean;
  readonly selection: SelectionObservation | null;
  readonly selectionRecovery: Readonly<{ context: string | null }> | null;
}
/**
 * MOR-4270: the frame input is the qualified geometry-facts record the
 * wiring derives from the shared stream (authority + health + geometry +
 * the stream's monotonic receipt); pixels never enter this projection.
 */
export interface ScopeFrameFacts {
  /** `hardware` is the original frame-facts name for native radio frames. */
  readonly source: ScopeGeometry['source'] | 'hardware';
  readonly receiver: number;
  readonly providerGeneration: number;
  readonly transportEpoch: number;
  readonly demanded: boolean;
  readonly transport: 'disconnected' | 'connecting' | 'connected' | 'reconnecting';
  readonly geometry: ScopeGeometry | null;
  readonly lastFrameHasPixels: boolean;
  readonly receipt: number;
}
export interface ScopePassbandDisplayInput {
  state: ServerState | null;
  caps: Capabilities | null;
  selection: { receiver: ReceiverId; slot: 'single' | 'A' | 'B' } | null;
  session: { state: 'disconnected' | 'connecting' | 'connected' | 'reconnecting'; epoch: number } | null;
  frame: ScopeFrameFacts | null;
}
const EMPTY_OBSERVATIONS: Observations = Object.freeze({});
const EMPTY_PATHS: readonly string[] = Object.freeze([]);
export const EMPTY_SCOPE_PASSBAND_DISPLAY: ScopePassbandDisplayState = Object.freeze({
  display: Object.freeze({ state: 'unknown', reason: 'not-observed' }),
  suspendedDisplay: null,
  identity: null, bandlessIdentity: null, context: null, domain: null, observations: EMPTY_OBSERVATIONS,
  geometryPaths: EMPTY_PATHS, receipt: 0, floors: null, frequencyHoldRecovery: false,
  selection: null, selectionRecovery: null,
});
const nonnegative = (n: unknown): n is number => typeof n === 'number' && Number.isFinite(n) && n >= 0;
const positive = (n: unknown): n is number => typeof n === 'number' && Number.isFinite(n) && n > 0;
const integer = (n: unknown): n is number => nonnegative(n) && Number.isSafeInteger(n);
const modeName = (value: string | undefined) => value?.trim().toUpperCase() ?? '';
function canonical(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === 'object') return Object.fromEntries(
    Object.entries(value).sort(([a], [b]) => a.localeCompare(b)).map(([key, item]) => [key, canonical(item)]));
  return value;
}
// MOR-4213: capability snapshots are replaced as a whole, never edited, so
// one canonical walk per snapshot is enough; this ran on every state
// delivery and scope frame.
const capabilityIdentities = new WeakMap<Capabilities, string>();
function capabilityIdentity(caps: Capabilities): string {
  let identity = capabilityIdentities.get(caps);
  if (identity === undefined) {
    identity = computeCapabilityIdentity(caps);
    capabilityIdentities.set(caps, identity);
  }
  return identity;
}
function computeCapabilityIdentity(caps: Capabilities): string {
  const tags = ['scope', 'dual_rx', 'filter_width', 'filter_width_readback', 'if_shift', 'pbt', 'data_mode'];
  return JSON.stringify(canonical({
    scheme: caps.vfoScheme, receivers: caps.receivers, readback: caps.vfoReadback,
    tags: tags.filter((tag) => caps.capabilities.includes(tag)),
    modes: caps.modes, filters: caps.filters, config: caps.filterConfig, bands: caps.freqRanges,
    min: caps.filterWidthMin, max: caps.filterWidthMax,
    pbt: caps.capabilities.includes('if_shift') ? undefined : caps.controls?.pbt_inner,
    shift: caps.capabilities.includes('if_shift') ? caps.controls?.if_shift : undefined,
  }));
}
interface Candidate {
  identity: string; bandlessIdentity: string | null; context: string; tuple: ScopePassbandTuple;
  stale: boolean; strict: boolean; frequencyCurrent: boolean; frequencyAligned: boolean;
  receiverIndependent: boolean;
}
interface Inspection {
  candidate: Candidate | null;
  domain: string | null;
  observations: Record<string, Observation>;
  geometryPaths: string[];
  receipt: number;
  reason: string;
  unsupported: boolean;
  /** True when the frame leg is a grant placeholder (see inspect). */
  placeholder: boolean;
  silent: boolean;
  selection: SelectionObservation | null;
  explicitSelectionBind: boolean;
}
function inspect(input: ScopePassbandDisplayInput): Inspection {
  const { state, caps, selection, session, frame: facts } = input;
  const geometry = facts?.geometry ?? null;
  const source = facts?.source === 'hardware' ? 'radio' : facts?.source;
  const result: Inspection = { candidate: null, domain: null, observations: {}, geometryPaths: [],
    receipt: integer(facts?.receipt) ? facts.receipt : 0,
    reason: 'identity-unresolved', unsupported: false, placeholder: false, silent: false,
    selection: null, explicitSelectionBind: false };
  if (!state || !caps || !selection || state.stateContractVersion !== 1 || caps.stateContractVersion !== 1
    || !integer(state.providerGeneration) || state.providerGeneration !== caps.providerGeneration
    || (selection.receiver !== 'MAIN' && selection.receiver !== 'SUB')) return result;
  const { topology, scope } = derivePresentationCapabilities(caps);
  if (!topology || !topology.operationalReceivers.includes(selection.receiver)
    || state.active !== selection.receiver || !Array.isArray(caps.capabilities)
    || !caps.capabilities.every((tag) => typeof tag === 'string')) return result;
  const key = selection.receiver === 'MAIN' ? 'main' : 'sub';
  const rx = state[key];
  if (!rx) return result;
  if (topology.structuralCount === 2) {
    const receiver = qualifyRadioDisplayObservation({ state, caps, path: 'active', structural: true, value: state.active });
    if (receiver.state !== 'current' && receiver.state !== 'stale') return result;
  }
  result.domain = JSON.stringify([state.providerGeneration, selection.receiver]);
  const has = (tag: string) => caps.capabilities.includes(tag);
  const native = has('if_shift');
  const pbtMechanism = has('pbt');
  const scale = native ? undefined : pbtRangeFromCaps(caps);
  const validScale = scale && scale.rawCenter > 0 && scale.displayMax > 0 && scale.displayMin < scale.displayMax;
  // MOR-5172: READ vs WRITE separation. `filter_width_readback` (loader-
  // derived from get_filter_width + a [filters.width] table) proves a width
  // reading can arrive — a radio like the G7250 reports its passband width
  // without accepting a width write, and its overlay is just as drawable.
  // `filter_width` stays the write-side tag and is not consulted here.
  // Passband shift is a KNOWN zero for a radio with neither `if_shift` nor
  // `pbt` (it cannot displace the band), exactly the known-zero the audio
  // scope already assumes (panel-props.ts toAudioSpectrumProps: ifShift 0).
  if ((source === 'radio' && !scope.hardwareScopeAvailable) || !has('filter_width_readback') || !caps.filters?.length
    || (!native && pbtMechanism && !validScale)) {
    result.unsupported = true; return result;
  }
  const geometryFields = native ? ['filterWidth', 'ifShift']
    : pbtMechanism ? ['filterWidth', 'pbtInner', 'pbtOuter'] : ['filterWidth'];
  result.geometryPaths = geometryFields.map((leaf) => `${key}.${leaf}`);
  let invalid = false;
  let stale = false;
  let heldReadbackConfirmed = true;
  const currentPaths = new Set<string>();
  function stalePathIsConfirmed(path: string): boolean {
    for (let candidate = path; candidate.length > 0;) {
      const status = state!.fieldStatus?.[candidate];
      if (status && (status.freshness === 'stale' || status.availability === 'stale')
        && !status.quality?.includes('confirmed')) return false;
      const separator = candidate.lastIndexOf('.');
      if (separator < 0) break;
      candidate = candidate.slice(0, separator);
    }
    return true;
  }
  function read<T extends Scalar>(path: string, value: T | null | undefined, radio = false): T | undefined {
    const args = { state, caps, path, value, structural: true };
    const observation = radio ? qualifyRadioDisplayObservation(args)
      : qualifyDisplayObservation({ ...args, receiver: selection!.receiver });
    if (observation.state !== 'current' && observation.state !== 'stale') { invalid = true; return undefined; }
    const confirmedHeld = observation.state === 'stale' && stalePathIsConfirmed(path);
    if (observation.state === 'stale') {
      stale = true;
      heldReadbackConfirmed &&= confirmedHeld;
    }
    if (observation.state === 'current' || confirmedHeld) currentPaths.add(path);
    result.observations[path] = Object.freeze({ value: observation.value,
      marker: state!.fieldStatus![path].lastObservedMonotonic! });
    for (let prefix = path; prefix.includes('.');) {
      prefix = prefix.slice(0, prefix.lastIndexOf('.'));
      const parent = state!.fieldStatus?.[prefix];
      if (parent) result.observations[prefix] = Object.freeze({ value: true, marker: parent.lastObservedMonotonic! });
    }
    return observation.value;
  }
  const width = read(`${key}.filterWidth`, rx.filterWidth ?? undefined);
  const shift = native ? read(`${key}.ifShift`, rx.ifShift) : undefined;
  const inner = native || !pbtMechanism ? undefined : read(`${key}.pbtInner`, rx.pbtInner);
  const outer = native || !pbtMechanism ? undefined : read(`${key}.pbtOuter`, rx.pbtOuter);
  if (topology.structuralCount === 2) read('active', state.active, true);
  const slots = topology.slots[selection.receiver];
  // MOR-5172, same rule the view model applies (MOR-4562): an 'ab' radio
  // with no slot readback at all (vfoReadback 'none', e.g. the G7250) has no
  // slot IDENTITY — the receiver-level selected-VFO leaves (CI-V 0x25/0x26)
  // are its evidence, so the overlay treats it as unslotted instead of
  // demanding a slot letter the radio can never report. A merely-unobserved
  // slot on a radio WITH slot readback keeps failing closed, exactly as
  // before.
  const slotted = slots !== null && !relativeVfoIdentityUnknown(state, caps, key);
  if (slotted) {
    const slot = read(`${key}.activeSlot`, rx.activeSlot);
    if ((selection.slot !== 'A' && selection.slot !== 'B') || slot !== selection.slot
      || !slots?.includes(selection.slot)) return result;
    if (session?.state === 'connected' && integer(session.epoch) && session.epoch > 0) {
      result.selection = Object.freeze({ slot: selection.slot,
        marker: result.observations[`${key}.activeSlot`].marker,
        context: JSON.stringify([state.providerGeneration, capabilityIdentity(caps), session.epoch, selection.receiver]),
      });
      result.explicitSelectionBind = state.fieldStatus?.[`${key}.activeSlot`]?.source?.source === 'command_response';
    }
  } else if (selection.slot !== 'single') return result;
  const position = slotted ? (selection.slot === 'A' ? rx.vfoA : rx.vfoB) : rx;
  const base = slotted ? `${key}.${selection.slot === 'A' ? 'vfoA' : 'vfoB'}` : key;
  let frequency = read(`${base}.freqHz`, position?.freqHz);
  let frequencyAligned = true;
  let frequencyCurrent = currentPaths.has(`${base}.freqHz`);
  const mode = modeName(read(`${base}.mode`, position?.mode));
  const filter = read(`${base}.${slotted ? 'filterNum' : 'filter'}`,
    slotted ? (selection.slot === 'A' ? rx.vfoA?.filterNum : rx.vfoB?.filterNum) ?? undefined : rx.filter ?? undefined);
  if (slotted) {
    if (modeName(read(`${key}.mode`, rx.mode)) !== mode
      || read(`${key}.filter`, rx.filter ?? undefined) !== filter) invalid = true;
    const mirror = read(`${key}.freqHz`, rx.freqHz);
    frequencyAligned = mirror === frequency;
    frequencyCurrent &&= currentPaths.has(`${key}.freqHz`);
    if (!frequencyAligned) {
      const selectedMarker = result.observations[`${base}.freqHz`]?.marker;
      const mirrorMarker = result.observations[`${key}.freqHz`]?.marker;
      if (!positive(mirror) || selectedMarker === undefined || mirrorMarker === undefined
        || selectedMarker === mirrorMarker) invalid = true;
      else if (mirrorMarker > selectedMarker) frequency = mirror;
    }
  }
  const data = has('data_mode') ? read(`${key}.dataMode`, rx.dataMode) : 'structurally-unsupported';
  // MOR-2497 step 2: PBT raw -> Hz on the lattice the radio actually snaps
  // to, whose spacing is the CURRENT mode's declared step (`pbtStepHz`,
  // #3519 — 50 Hz in SSB/CW/RTTY, 200 Hz in AM) and whose span is the
  // CURRENT filter width. Three step cases:
  // - the mode declares a step: convert on the lattice; a width that forms
  //   no lattice yields `null`, the same refusal an unreadable PBT gets;
  // - another mode declares one but this one does not (FM): the mode has no
  //   twin PBT, so there is no PBT reading at all and the shift is the
  //   KNOWN zero of a passband that cannot be displaced — the display and
  //   its overlay stay valid (owner ruling 2026-09-17);
  // - no mode declares one (a payload predating the field): PBT may really
  //   be engaged and nothing can convert it, so the reading keeps failing
  //   closed — never a 50 Hz fallback, never a pretended zero;
  // - the radio declares NO shift mechanism at all (MOR-5172 — neither
  //   `if_shift` nor `pbt`, e.g. the G7250): the passband cannot be
  //   displaced, so the shift is the KNOWN zero, the same zero the audio
  //   scope assumes. This is the one case with no PBT fields at all, so the
  //   geometry paths above carry the width alone.
  // In the zero cases the strict authority carries no shift reading either
  // (the view-model PBT fields are non-structural there), so the comparison
  // below pins `strict.ifShiftHz` to null rather than to the tuple's 0 —
  // one fact stated two ways, pinned so the two sides move together.
  const modeConfig = resolveFilterModeConfig(caps, mode, rx.dataMode ?? undefined);
  const pbtStep = modeConfig?.pbtStepHz;
  const shiftKnownZero = !native && (!pbtMechanism
    || (pbtStep === undefined && !modeHasTwinPbt(caps, modeConfig)));
  const toHz = (raw: number): number | null => (
    width === undefined || pbtStep === undefined ? null : measuredPbtRawToHz(raw, width, pbtStep)
  );
  const innerHz = !native && pbtMechanism && validScale && inner !== undefined ? toHz(inner) : null;
  const outerHz = !native && pbtMechanism && validScale && outer !== undefined ? toHz(outer) : null;
  const passbandShift: PassbandShift | null = native
    ? typeof shift === 'number' && Number.isFinite(shift) ? { kind: 'if-shift', hz: shift } : null
    : shiftKnownZero ? { kind: 'none' }
      : innerHz !== null && outerHz !== null ? { kind: 'twin-pbt', innerHz, outerHz } : null;
  if (invalid || !positive(frequency) || !positive(width) || !mode || !caps.modes?.some((m) => modeName(m) === mode)
    || !integer(filter) || filter === 0 || !caps.filters.includes(`FIL${filter}`)
    || (has('data_mode') && !integer(data)) || passbandShift === null) {
    result.reason = 'invalid-observation'; return result;
  }
  if (!session || session.state !== 'connected' || !integer(session.epoch) || session.epoch === 0) return result;
  result.reason = 'frame-unavailable';
  const receiver = selection.receiver === 'MAIN' ? 0 : 1;
  if (!facts || !geometry || geometry.source !== source
    || facts.receiver !== receiver
    || facts.providerGeneration !== state.providerGeneration
    || facts.transport !== 'connected' || !facts.demanded
    || !integer(facts.transportEpoch) || facts.transportEpoch === 0
    || ((source === 'radio' || geometry.receiver !== null) && geometry.receiver !== receiver)
    || (!geometry.hasPixels && (geometry.outOfRange || !facts.lastFrameHasPixels))
    || !integer(geometry.mode) || geometry.mode > 255
    || (source !== 'radio' && (!integer(geometry.width) || geometry.width === 0))
    || !Number.isFinite(geometry.view.startHz) || !Number.isFinite(geometry.view.endHz)
    || geometry.view.endHz <= geometry.view.startHz
    || !nonnegative(facts.receipt) || facts.receipt === 0) return result;
  // A health tick can mark a grant fresh using the last frame's receipt.
  // Pixel presence distinguishes the grant from actual frame evidence.
  result.placeholder = !geometry.hasPixels && facts.lastFrameHasPixels;
  result.silent = geometry.hasPixels && geometry.freshness !== 'fresh';
  const shiftHz = passbandShift.kind === 'twin-pbt' ? deriveIfShift(passbandShift.innerHz, passbandShift.outerHz)
    : passbandShift.kind === 'if-shift' ? passbandShift.hz : 0;
  const tuple = Object.freeze({ frequencyHz: frequency, mode, widthHz: width, shiftHz, shift: Object.freeze(passbandShift),
    frameMode: geometry.mode, startHz: geometry.view.startHz, endHz: geometry.view.endHz });  // A held-stale value carrying provider-confirmed readback is still an
  // authoritative radio fact.  IC-7610 polling intervals intentionally exceed
  // some field max-age windows, so requiring every passband leaf to be fresh in
  // the same scope frame made the overlay appear only during brief poll
  // coincidences and left its resize handle unusable.  Unconfirmed stale facts
  // retain the conservative stale/first-stale behavior below.
  const effectiveStale = stale && !heldReadbackConfirmed;
  const strict = effectiveStale ? null : toSpectrumAuthority(state, caps);
  const flatBands = flattenBands(caps.freqRanges ?? []);
  const frameSourceIdentity = source === 'radio' ? ['hardware'] : [geometry.source, geometry.sourceId, geometry.receiver];
  const context = [state.providerGeneration, capabilityIdentity(caps), session.epoch, facts.transportEpoch,
    selection.receiver, selection.slot, mode, filter, data, ...frameSourceIdentity, geometry.mode];
  result.candidate = {
    tuple, stale: effectiveStale, frequencyCurrent, frequencyAligned,
    receiverIndependent: geometry.receiver === null,
    context: JSON.stringify(context),
    identity: JSON.stringify([...context, frequency, geometry.view.startHz, geometry.view.endHz]),
    // FIX follow views clip against native edges, so tuning can change their
    // width without changing any RF evidence. CENTER still pins the span.
    bandlessIdentity: flatBands.length === 0 ? null
      : JSON.stringify([...context, geometry.mode === 1 || geometry.mode === 3
        ? null : geometry.view.endHz - geometry.view.startHz]),
    strict: frequencyAligned && !!strict && strict.receiver === receiver && strict.frequencyHz === frequency
      && modeName(strict.mode ?? undefined) === mode && strict.filter === `FIL${filter}`
      && strict.filterWidthHz === width
      && (passbandShift.kind === 'twin-pbt'
        ? strict.pbtInnerHz === passbandShift.innerHz && strict.pbtOuterHz === passbandShift.outerHz
        : strict.ifShiftHz === (passbandShift.kind === 'none' ? null : passbandShift.hz))
      && (!has('data_mode') || strict.dataMode === data),
  };
  return result;
}
function geometryMarkers(paths: readonly string[], observations: Observations): Markers {
  return Object.freeze(Object.fromEntries(paths.flatMap((path) =>
    observations[path] ? [[path, observations[path].marker]] : [])));
}
function mergeMarkers(...vectors: Markers[]): Markers {
  const merged: Record<string, number> = {};
  for (const vector of vectors) for (const [path, marker] of Object.entries(vector)) {
    merged[path] = Math.max(merged[path] ?? -1, marker);
  }
  return Object.freeze(merged);
}
function active(display: ScopePassbandDisplay): display is ActivePassband {
  return display.state === 'current' || display.state === 'stale';
}
export function projectScopePassbandDisplay(
  previous: ScopePassbandDisplayState, input: ScopePassbandDisplayInput,
): ScopePassbandDisplayState {
  const next = inspect(input);
  const candidate = next.candidate;
  const sameDomain = next.domain !== null && previous.domain === next.domain;
  const changedIdentity = !!candidate && previous.identity !== null && candidate.identity !== previous.identity;
  const regression = sameDomain && Object.entries(next.observations).some(([path, observation]) => {
    const old = previous.observations[path];
    return old && (observation.marker < old.marker
      || (observation.marker === old.marker && observation.value !== old.value));
  });
  const changedGeometry = next.geometryPaths.some((path) =>
    next.observations[path]?.value !== previous.observations[path]?.value);
  const receiptRegression = candidate !== null && next.receipt < previous.receipt;
  const selectionChanged = next.selection !== null && previous.selection !== null
    && next.selection.context === previous.selection.context && next.selection.slot !== previous.selection.slot
    && next.selection.marker > previous.selection.marker && !regression && !receiptRegression;
  const selectionRebound = next.explicitSelectionBind && next.selection !== null && previous.selection !== null
    && next.selection.context === previous.selection.context && next.selection.slot === previous.selection.slot
    && next.selection.marker > previous.selection.marker && !regression && !receiptRegression;
  const selectionBoundary = selectionChanged || selectionRebound;
  const recoveryContext = candidate?.bandlessIdentity ?? null;
  let selectionRecovery = selectionBoundary ? { context: recoveryContext } : previous.selectionRecovery;
  if (selectionRecovery && (regression || receiptRegression || !next.selection
    || (!selectionBoundary && next.selection.context !== previous.selection?.context)
    || (selectionRecovery.context !== null && recoveryContext !== selectionRecovery.context))) {
    selectionRecovery = null;
  }
  if (selectionRecovery && selectionRecovery.context === null && recoveryContext !== null) {
    selectionRecovery = { context: recoveryContext };
  }
  const recoveryCancelled = previous.selectionRecovery !== null && selectionRecovery === null;
  const priorDisplay = previous.suspendedDisplay ?? previous.display;
  const hasTuple = active(priorDisplay);
  const previousTuple = hasTuple ? tupleOf(priorDisplay) : null;
  const wasTranslated = hasTuple && priorDisplay.translated === true;
  const sameRadioShape = candidate !== null && sameDomain && candidate.context === previous.context
    && (candidate.stale || candidate.strict || !candidate.frequencyAligned)
    && !regression && !receiptRegression && !changedGeometry && !selectionRecovery;
  const waitingForFrame = next.silent || (previous.suspendedDisplay !== null
    && (next.placeholder || next.receipt <= previous.receipt));
  // Scope silence hides the tuple. A new frame in the same scope and radio
  // context can resume it using the evidence already held before the gap.
  if (waitingForFrame && hasTuple && sameRadioShape) {
    return Object.freeze({ ...previous, receipt: Math.max(previous.receipt, next.receipt),
      observations: Object.freeze({ ...previous.observations, ...next.observations }),
      display: Object.freeze({ state: 'unknown', reason: 'frame-unavailable' }), suspendedDisplay: priorDisplay });
  }
  const interrupted = waitingForFrame || (previous.suspendedDisplay !== null && !sameRadioShape);
  const continuous = candidate !== null && candidate.bandlessIdentity !== null
    && candidate.bandlessIdentity === previous.bandlessIdentity;
  // MOR-4387 (owner build-4): a window-only change — the ZOOM preset
  // regrant changes the frame's start/end/width while every evidence leg
  // (context: generation/caps/session/transport/receiver/slot/mode/filter/
  // DATA/frame mode) and the carried frequency stay identical — RESEATS the
  // tuple onto the new window instead of retiring it. The tuple's window
  // legs only record the sample plane the facts were proven against; the
  // overlay geometry (passband-geometry.ts) reads the RF legs alone, so the
  // reseat draws nothing unproven. Retiring here cost a full geometry
  // re-observation cycle (crossedFloors waits for fresh filterWidth/PBT
  // markers), which was the owner's ~1 s passband blink. Guards: the window
  // must actually move (an unchanged projection is a plain retain), a
  // translated (mid-recovery) tuple still retires — its facts were never
  // re-proven against the current plane — and a mode, DATA, filter-width,
  // provider or frame-mode change keeps the context unequal and still
  // retires: an unknown width is never drawn.
  const holdingGrant = !interrupted && next.placeholder && candidate !== null && previousTuple !== null
    && sameDomain && candidate.context === previous.context
    && candidate.tuple.frequencyHz === previousTuple.frequencyHz
    && !wasTranslated && !regression && !receiptRegression && !changedGeometry
    && !candidate.stale && candidate.strict && !selectionRecovery;
  if (holdingGrant) return previous;
  const reseating = !interrupted && !next.placeholder && candidate !== null && previousTuple !== null
    && (!continuous || candidate.receiverIndependent)
    && sameDomain && previous.context !== null && candidate.context === previous.context
    && (candidate.tuple.startHz !== previousTuple.startHz || candidate.tuple.endHz !== previousTuple.endHz)
    && candidate.tuple.frequencyHz === previousTuple.frequencyHz
    && !wasTranslated && !regression && !receiptRegression && !changedGeometry
    && !candidate.stale && candidate.strict && !selectionRecovery;
  const holdingFrequency = !interrupted && hasTuple && continuous && candidate !== null
    && !candidate.frequencyCurrent && candidate.frequencyAligned
    && !regression && !receiptRegression && !changedGeometry;
  const invalid = interrupted || next.placeholder || !candidate || regression || receiptRegression || (!candidate.stale && !candidate.strict)
    || ((candidate.stale || wasTranslated) && changedGeometry)
    || (wasTranslated && !candidate.frequencyCurrent && !holdingFrequency);
  const canTranslate = !interrupted && !next.placeholder && !reseating && hasTuple && continuous && candidate !== null
    && candidate.frequencyCurrent && !regression && !receiptRegression && !changedGeometry
    && (candidate.stale || candidate.strict || !candidate.frequencyAligned);
  const translating = canTranslate && (changedIdentity || wasTranslated);
  const domainChange = previous.floors !== null && next.domain !== null && previous.floors.domain !== next.domain;
  // Dropping a live tuple is a retirement. A frequency step that arrives after
  // the tuple is already gone is not: the identity contains the frequency, so
  // treating that step as another retirement both re-arms the geometry floors
  // and vetoes capture, and recapture then waits for a complete geometry set
  // newer than the latest step instead of the retirement that dropped the tuple.
  const retire = !selectionRecovery && ((hasTuple && (invalid || changedIdentity)
    && !translating && !holdingFrequency && !reseating) || domainChange || recoveryCancelled);
  let floors = previous.floors;
  if (selectionBoundary) {
    floors = Object.freeze({ domain: next.domain, receipt: previous.receipt,
      geometry: Object.freeze(Object.fromEntries(next.geometryPaths.map((path) => [path, next.selection!.marker]))),
    });
  } else if (retire || (holdingFrequency && !previous.frequencyHoldRecovery)
    || (translating && !previous.frequencyHoldRecovery
      && (!wasTranslated || candidate.tuple.frequencyHz !== tupleOf(priorDisplay).frequencyHz))) {
    const domain = next.domain ?? previous.domain;
    floors = Object.freeze({ domain, receipt: Math.max(previous.receipt, next.receipt),
      geometry: mergeMarkers(
        previous.floors?.domain === domain ? previous.floors.geometry : {},
        previous.domain === domain ? geometryMarkers(previous.geometryPaths, previous.observations) : {},
        next.domain === domain ? geometryMarkers(next.geometryPaths, next.observations) : {},
      ) });
  }
  const crossedFloors = !floors || (floors.domain === next.domain && next.receipt > floors.receipt
    && next.geometryPaths.every((path) => next.observations[path]
      && next.observations[path].marker > (floors.geometry[path] ?? -1)));
  // An independent producer's window can stay put while the radio tunes.
  const axisAligned = candidate && (candidate.receiverIndependent || isRadioOwnedWindowScope(candidate.tuple.frameMode)
    || candidate.tuple.frequencyHz === (candidate.tuple.startHz + candidate.tuple.endHz) / 2);
  const canRetain = hasTuple && !selectionRecovery && !retire && !invalid && !translating;
  const canCapture = !interrupted && !next.placeholder && candidate && !candidate.stale && candidate.strict && !regression
    && !receiptRegression && !retire && crossedFloors && (!selectionRecovery || axisAligned);
  const display: ScopePassbandDisplay = holdingFrequency
    ? { state: 'stale', translated: true, tuple: {
      ...tupleOf(priorDisplay), frameMode: candidate!.tuple.frameMode,
      startHz: candidate!.tuple.startHz, endHz: candidate!.tuple.endHz,
    } }
    : translating
    ? crossedFloors && axisAligned && !candidate.stale && candidate.strict
      ? { state: 'current', tuple: candidate.tuple }
      : { state: 'stale', tuple: candidate.tuple, translated: true }
    // The reseat must win over canRetain: a retained tuple would keep the
    // OLD window legs, while the reseat publishes the candidate's — the
    // sample plane the display now paints against.
    : reseating
    ? { state: 'current', tuple: candidate!.tuple }
    : canRetain || canCapture
    ? { state: candidate!.stale ? 'stale' : 'current',
      tuple: canRetain && !changedGeometry ? tupleOf(priorDisplay) : candidate!.tuple }
    : next.unsupported ? { state: 'unsupported' }
      : { state: 'unknown', reason: retire ? 'retired' : waitingForFrame || next.placeholder ? 'frame-unavailable' : candidate?.stale ? 'first-stale'
        : candidate ? 'awaiting-evidence' : next.reason };
  const observations: Record<string, Observation> = next.domain === null || sameDomain
    ? { ...previous.observations } : {};
  for (const [path, observation] of Object.entries(next.observations)) {
    const highWater = observations[path];
    if (!highWater || observation.marker > highWater.marker) observations[path] = observation;
  }
  return Object.freeze({
    display: Object.freeze(display), suspendedDisplay: null, identity: candidate?.identity ?? previous.identity,
    bandlessIdentity: candidate?.bandlessIdentity ?? null,
    context: candidate?.context ?? previous.context,
    domain: next.domain ?? previous.domain,
    observations: Object.freeze(observations),
    geometryPaths: Object.freeze([...next.geometryPaths]), receipt: Math.max(previous.receipt, next.receipt),
    floors: active(display) && !display.translated ? null : floors,
    frequencyHoldRecovery: (holdingFrequency || previous.frequencyHoldRecovery)
      && active(display) && display.translated === true,
    selection: regression ? previous.selection : next.selection ?? previous.selection,
    selectionRecovery: active(display) && !display.translated ? null
      : selectionRecovery && Object.freeze(selectionRecovery),
  });
}
function tupleOf(display: ScopePassbandDisplay): ScopePassbandTuple {
  if (!active(display)) throw new Error('Passband tuple unavailable');
  return display.tuple;
}

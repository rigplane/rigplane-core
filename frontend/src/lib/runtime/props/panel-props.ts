/**
 * panel-props — pure state→props mappers for the runtime layer.
 *
 * Duplicate of `components-v2/wiring/state-adapter` mappers, created as a
 * stepping stone to eliminate the `lib/runtime` → `components-v2` dependency
 * (epic #959, issue #996).
 *
 * RULES:
 *  - NO imports from `components-v2/*`
 *  - Import filter helpers from `$lib/radio/filter-controls`
 *  - Import types from `$lib/types/*`
 */

import type { MemoryChannelTag, ReceiverState, ServerState } from '$lib/types/state';
import type { Capabilities, FilterModeConfig } from '$lib/types/capabilities';
import type { BreakInChoice, ControlDomain } from '$lib/types/capabilities';
import {
  controlDisplayDomain,
  deriveIfShift,
  measuredPbtDisplayDomain,
  measuredPbtRawToHz,
  nrRawToDisplay,
  projectNrLevel,
  controlDisplaySteps,
  resolveControlContract,
} from '$lib/radio/filter-controls';
import type { NrLevelProjection, ControlDisplayDomain } from '$lib/radio/filter-controls';
import { decodeControlDomain, encodeControlDomain } from '$lib/radio/control-domain';
import { preampChoicesFor } from '$lib/radio/preamp-band-groups';
import {
  getFieldAvailabilityMessage, getFieldStatus, isFieldAvailable, isFieldFreshlyObserved, isFieldRead,
} from '$lib/state/field-status';
import { finiteValue } from '../../../primitives/reading-text';
import { FULL_RF_POWER_SCALE, type RfPowerScale } from '../../../primitives/scalar/value-control-core';
import { modInputStateKey, modInputsOffered } from '$lib/radio/mod-input';
import { knownMemoryName } from '../memory-names.svelte';

/* ── Private helpers ─────────────────────────────────────────── */

function activeRx(state: ServerState): ReceiverState {
  return state.active === 'SUB' ? state.sub : state.main;
}

function activeReceiverKey(state: ServerState): 'main' | 'sub' {
  return state.active === 'SUB' ? 'sub' : 'main';
}

function hasCap(caps: Capabilities | null, name: string): boolean {
  try {
    return caps?.capabilities?.includes(name) ?? false;
  } catch {
    return false;
  }
}

function topFieldAvailable(state: ServerState | null, field: string): boolean {
  return isFieldAvailable(state, field);
}

function activeFieldAvailable(state: ServerState | null, field: string): boolean {
  if (!state) return false;
  return isFieldAvailable(state, `${activeReceiverKey(state)}.${field}`);
}

/**
 * The narrow value for table selection (MOR-4434): the reading only when
 * the active receiver's narrow leaf is freshly observed, else `null`
 * (unknown) so the wide table applies. Stale counts as unknown — the
 * backend's `_observed_receiver_narrow` reads the same way, so commit
 * validation and the admission hint can never disagree on a held value.
 */
function activeFreshNarrow(state: ServerState | null, value: boolean | null | undefined): boolean | null {
  if (!state) return null;
  return isFieldFreshlyObserved(state, `${activeReceiverKey(state)}.narrow`) ? (value ?? null) : null;
}

function activeFieldShown(state: ServerState | null, field: string): boolean {
  if (!state) return false;
  return isFieldRead(state, `${activeReceiverKey(state)}.${field}`);
}

/**
 * MOR-6872: whether the active receiver's radio AF level carries an observed
 * reading. The one freshness check the shipped panel and the instrument host
 * share: `toRxAudioProps.afLevelObserved` (which `RxAudioPanel.svelte` gates
 * its silence hint on) and `deriveRxAudio`'s `afLevel.reading.status` (which
 * `RxAudioInstrumentHost.svelte` gates its silence hint on) — a stored 0
 * with no observation must read as unread in both, never as radio silence.
 */
export function isActiveRadioAfObserved(state: ServerState | null): boolean {
  if (!state) return false;
  return topFieldAvailable(state, `${activeReceiverKey(state)}.afLevel`);
}

function fieldObserved(state: ServerState | null, field: string): boolean {
  const status = state?.fieldStatus?.[field];
  return status?.observed === true
    && (status.freshness === 'fresh' || status.freshness === 'stale')
    && (status.availability === 'available' || status.availability === 'stale');
}

/**
 * Whether a single-RX A/B surface must remain in Selected/Unselected mode.
 *
 * Current servers declare the provider readback contract explicitly. For an
 * older compatible capabilities payload, absence of any observed absolute A
 * and B slot facts is the conservative signal that literal A/B identity is
 * not available. State values alone are deliberately insufficient because
 * legacy receiver defaults can contain fabricated-looking slot objects.
 */
export function relativeVfoIdentityUnknown(
  state: ServerState | null,
  caps: Capabilities | null,
  receiverKey: 'main' | 'sub' = 'main',
): boolean {
  if (!state || !caps || caps.receivers !== 1 || caps.vfoScheme !== 'ab') return false;
  // MOR-5291: slots that report only a frequency name no VFO's mode or filter,
  // so a confirmed slot letter does not make the selected readout slotted.
  if (caps.vfoReadback === 'selected_unselected' || hasFrequencyOnlySlots(state, caps, receiverKey)) return true;
  // MOR-5388: on a `none` provider a slot letter alone (the absolute A/B
  // marker) names no mode or filter either; only slot readings below do.
  if (caps.vfoReadback !== 'none' && fieldObserved(state, `${receiverKey}.activeSlot`)) return false;
  // `none` (a provider with no A/B readback, e.g. the Xiegu G7250/X6100/X6200
  // over CI-V) names no slot either: it takes the same evidence rule as an
  // older payload, so the selected VFO's readout is not blanked (MOR-4562).
  if (caps.vfoReadback !== undefined && caps.vfoReadback !== 'none') return false;

  // Slot frequencies alone name no VFO's mode or filter, so they are not slot
  // identity (MOR-5291): see `absoluteSlotFrequenciesObserved`.
  const hasObservedAbsoluteSlots = (['vfoA', 'vfoB'] as const).every((slotKey) =>
    (['mode', 'filterNum', 'dataMode'] as const).some((leaf) =>
      fieldObserved(state, `${receiverKey}.${slotKey}.${leaf}`),
    ),
  );
  return !hasObservedAbsoluteSlots;
}

/**
 * MOR-7235 — can the operator choose VFO A or VFO B on this radio? The one
 * answer on the page: the keys and the `set_vfo` intent both read it. The
 * server states it in `vfoSelect`; an older server does not, and then the
 * scheme decides, or the provider's tag on a single readout.
 */
export function vfoSlotSelectable(caps: Capabilities | null | undefined): boolean {
  if (caps == null) return false;
  if (caps.vfoSelect !== undefined) return caps.vfoSelect;
  return caps.vfoScheme === 'ab' || caps.vfoScheme === 'main_sub'
    || (caps.vfoScheme === 'single'
      && Array.isArray(caps.capabilities) && caps.capabilities.includes('vfo'));
}

/**
 * MOR-7235 — is there a VFO A/B pair to draw keys for? On `main_sub` a letter
 * is accepted for the active receiver, but its state names no pair.
 */
export function hasVfoKeyPair(caps: Capabilities | null | undefined): boolean {
  return (caps?.vfoScheme === 'ab' || caps?.vfoScheme === 'single') && vfoSlotSelectable(caps);
}

/**
 * MOR-5718 — can the operator switch the radio's A/B selection on a `single`
 * state? The state's SHAPE (one receiver-level readout: the selected VFO)
 * and the SELECTION are two facts, gated independently. A provider-owned
 * backend (an external rigctld) reports one readout whatever `--model` says,
 * and its `vfo` tag says the daemon answered its VFO and accepts the switch.
 * The same rule lets the selector render and the `set_vfo` intent through,
 * so a daemon that refuses its VFO probe shows the readout with nothing
 * to select.
 */
export function singleReadoutAbSelection(caps: Capabilities | null | undefined): boolean {
  return caps?.vfoScheme === 'single' && vfoSlotSelectable(caps);
}

/**
 * MOR-7263 — the VFO an external rigctld says it uses. Its state is one
 * readout without named rows, so the letter is read from the receiver.
 */
export function singleReadoutLetter(
  state: ServerState | null, caps: Capabilities | null | undefined, receiver: 'MAIN' | 'SUB',
): 'A' | 'B' | null {
  if (receiver !== 'MAIN' || !singleReadoutAbSelection(caps)
    || !isFieldFreshlyObserved(state, 'main.activeSlot')) return null;
  const letter = state?.main?.activeSlot;
  return letter === 'A' || letter === 'B' ? letter : null;
}

/**
 * Some slot reports a mode, filter or data mode of its own. Slot frequencies
 * alone do not, and a width read without a slot tag belongs to no named slot
 * (MOR-5291), so the passband must not be labelled with one.
 */
export function slotCarriesModeOrFilter(
  state: ServerState | null,
  receiverKey: 'main' | 'sub' = 'main',
): boolean {
  return !!state && (['vfoA', 'vfoB'] as const).some((slotKey) =>
    (['mode', 'filterNum', 'dataMode'] as const).some((leaf) =>
      fieldObserved(state, `${receiverKey}.${slotKey}.${leaf}`),
    ),
  );
}

/**
 * A provider that publishes no relative readback (`none`) and reports slot
 * frequencies without any slot mode or filter: the slots are frequency rows,
 * not identity for the selected readout (MOR-5291).
 */
export function hasFrequencyOnlySlots(
  state: ServerState | null,
  caps: Capabilities | null,
  receiverKey: 'main' | 'sub' = 'main',
): boolean {
  return !!caps && (caps.vfoReadback === undefined || caps.vfoReadback === 'none')
    && absoluteSlotFrequenciesObserved(state, receiverKey)
    && !slotCarriesModeOrFilter(state, receiverKey);
}

/**
 * An absolute slot frequency (CI-V 0x25 00/01) is observed on this receiver.
 * One answer is enough: each slot row shows as soon as its own slot answers
 * (MOR-5382).
 */
export function absoluteSlotFrequenciesObserved(
  state: ServerState | null,
  receiverKey: 'main' | 'sub' = 'main',
): boolean {
  return !!state && (['vfoA', 'vfoB'] as const).some((slotKey) =>
    fieldObserved(state, `${receiverKey}.${slotKey}.freqHz`),
  );
}

/* ── VFO ─────────────────────────────────────────────────────── */

// The tag's shape is declared in `$lib/types/state` — the semantic view-model
// contract types it too and may import nothing from `$lib/runtime/` — and is
// re-exported for the consumers of `VfoStateProps.memoryTag`.
export type { MemoryChannelTag };

type TuningState = Pick<ServerState, 'tuningSource' | 'memoryChannel' | 'memoryChannelName'>
  & Partial<Pick<ServerState,
    'active' | 'lastCommandedSource' | 'lastRecalledGroup' | 'lastRecalledChannel'>>;

export interface TuningSourceView {
  source: 'vfo' | 'memory';
  /** `radio`: its own report. `rigplane`: what we last selected on a radio
   *  that has no such report. */
  selectedBy: 'radio' | 'rigplane';
  channel: number | null;
  name: string | null;
}

const isTuningSource = (value: unknown): value is TuningSourceView['source'] =>
  value === 'vfo' || value === 'memory';
const channelNumber = (value: number | null | undefined): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

/**
 * MOR-5861: one answer to "VFO or memory" for every reader. The radio's own
 * report wins, and a report this client does not know stays unknown. Only a
 * radio that reports nothing is answered from the last select it acknowledged.
 * That select belongs to the receiver it was sent to, so it is not claimed
 * while SUB is active: the tag is MAIN's.
 */
export function tuningSourceView(state: TuningState | null): TuningSourceView | null {
  if (state === null) return null;
  if (state.tuningSource != null) {
    return isTuningSource(state.tuningSource) ? {
      source: state.tuningSource,
      selectedBy: 'radio',
      channel: channelNumber(state.memoryChannel),
      name: state.memoryChannelName?.trim() || null,
    } : null;
  }
  if (!isTuningSource(state.lastCommandedSource) || state.active === 'SUB') return null;
  const channel = channelNumber(state.lastRecalledChannel);
  return {
    source: state.lastCommandedSource,
    selectedBy: 'rigplane',
    channel,
    name: knownMemoryName(channelNumber(state.lastRecalledGroup), channel),
  };
}

/**
 * MOR-5759: one derivation of the memory tag, shared by every layout that
 * draws the main VFO. `null` in VFO mode, for an unknown source, and for a
 * radio that reports the memory mode without a channel number. A memory mode
 * RigPlane selected without naming a channel (the V/M key) is `MEM` alone.
 */
export function memoryChannelTag(state: TuningState | null): MemoryChannelTag | null {
  const view = tuningSourceView(state);
  if (view?.source !== 'memory') return null;
  const { channel, name } = view;
  const mark = view.selectedBy === 'rigplane' ? { selectedByRigPlane: true as const } : {};
  if (channel === null) {
    return view.selectedBy === 'radio' ? null
      : { channel, name: null, text: 'MEM', forms: ['MEM'], ...mark };
  }
  // MOR-5853: the forms are built here, in the one derivation — `MEM 25` and
  // `M25` are what a narrower box falls back to, so no face shortens a tag
  // its own way. Without a name the full form already is the medium one.
  const medium = `MEM ${channel}`;
  const forms: MemoryChannelTag['forms'] = name
    ? [`MEM ${channel} · ${name}`, medium, `M${channel}`]
    : [medium, `M${channel}`];
  return { channel, name, text: forms[0], forms, ...mark };
}

export interface VfoStateProps {
  receiver: 'main' | 'sub';
  freq: number;
  mode: string;
  filter: string;
  sValue: number;
  isActive: boolean;
  badges: Record<string, boolean | string>;
  rit?: { active: boolean; offset: number };
  /** MOR-5759: present on the MAIN receiver only while the radio tunes a
   *  memory; absent in VFO mode and on the sub receiver. */
  memoryTag?: MemoryChannelTag | null;
}

export function toVfoProps(
  state: ServerState | null,
  receiver: 'main' | 'sub',
): VfoStateProps {
  if (!state) {
    return {
      receiver,
      // MOR-1409 A11: no fabricated 14.074 MHz / USB / FIL1 stand-ins — an
      // unobserved VFO stays unknown. `freq`/`mode`/`filter` keep their
      // `number`/`string` contract, so the sentinel is a value that can
      // never be mistaken for a real reading (`NaN` never equals a real
      // frequency; `''` never equals a real mode/filter label, which are all
      // non-empty — MOR-2673). The empty string is the drawn form of an
      // unlit LCD segment: renderers draw it as nothing in a reserved slot.
      freq: Number.NaN,
      mode: '',
      filter: '',
      sValue: Number.NaN,
      isActive: receiver === 'main',
      badges: {},
    };
  }

  const rx = state[receiver];
  if (!rx) {
    return {
      receiver,
      freq: Number.NaN,
      mode: '',
      filter: '',
      sValue: Number.NaN,
      isActive: receiver === 'main',
      badges: {},
    };
  }
  const isActive = (state.active === 'SUB') === (receiver === 'sub');

  // Always show all possible badges, active state determines if they light up
  const badges: Record<string, boolean | string> = {
    'NB': rx.nb ?? false,
    'NR': rx.nr ?? false,
    'DIGI-SEL': rx.digisel ?? false,
    'IP+': rx.ipplus ?? false,
    'ANF': rx.autoNotch ?? false,
    'NOTCH': rx.manualNotch ?? false,
    'ATT': (rx.att ?? 0) > 0,
    'PRE': (rx.preamp ?? 0) > 0,
    // Owner ruling 2026-09-23 (MOR-2546, extends #3591): RFG lights only
    // while RF gain is REDUCED, judged on the displayed percentage exactly
    // like the VFO deck's `levelFormatsBelowMax` (semantic/format-level.ts):
    // a raw 254/255 rounds to 100% and counts as maximum. This runtime-props
    // file must not import semantic/ (eslint lib/runtime isolation), so the
    // single-rounding comparison is inlined over the same snapshot-normalized
    // 0..1 fraction. `true` keeps the lit 'RFG' lamp; `''` empties it —
    // VfoPanel keeps the fixed-width lamp slot and hides an empty lamp from
    // assistive tech.
    'RFG': rx.rfGain != null && Math.round(rx.rfGain * 100) < 100 ? true : '',
    'SQL': (rx.squelch ?? 0) > 0,
    'ATU': (state.tunerStatus ?? 0) > 0,
  };

  // Dynamic badges (only show when active)
  if (rx.dataMode) badges['DATA'] = true;
  if (state.split) badges['SPLIT'] = true;
  if ((state.tunerStatus ?? 0) === 2) badges['TUNE'] = true;

  const filters = ['FIL1', 'FIL2', 'FIL3'];
  // MOR-2683: an unread filter projects the empty string — the same unread
  // sentinel `mode` carries (MOR-2673) — never the first filter's label.
  // `''` never equals a real, non-empty filter label, so a comparison
  // consumer can never light a choice for a reading that never arrived.
  const fil = rx.filter;
  const filterLabel = fil == null ? '' : (filters[fil - 1] ?? `FIL${fil}`);

  // MOR-5759: absent (not `null`) in VFO mode and on the sub receiver, so a
  // radio that never reports the fields projects exactly as before.
  const memoryTag = receiver === 'main' ? memoryChannelTag(state) : null;

  return {
    receiver,
    freq: rx.freqHz ?? Number.NaN,
    mode: rx.mode ?? '',
    filter: filterLabel,
    sValue: rx.sMeter ?? Number.NaN,
    isActive,
    badges,
    rit: state.ritOn
      ? { active: true, offset: state.ritFreq ?? 0 }
      : undefined,
    ...(memoryTag !== null ? { memoryTag } : {}),
  };
}

/* ── VFO Ops (split / swap / etc.) ──────────────────────────── */

export interface VfoOpsProps {
  splitActive: boolean;
  /** Whether the `split` field is honestly observed — the SPLIT keys expose
   *  the confirmed state and stay disabled until observed (MOR-2979). */
  splitKnown: boolean;
  txVfo: 'main' | 'sub';
  dualWatch: boolean;
  mainSubTracking: boolean;
}

export function toVfoOpsProps(
  state: ServerState | null,
  _caps: Capabilities | null,
): VfoOpsProps {
  const split = state?.split ?? false;
  const txVfo: 'main' | 'sub' = split ? 'sub' : 'main';

  return {
    splitActive: split,
    // MOR-2979: the SPLIT keys stay rendered (EssentialsPanel has no
    // visibility gate), so the props must carry knownness — the field must
    // be available AND present, never the collapsed `?? false`.
    splitKnown: topFieldAvailable(state, 'split') && typeof state?.split === 'boolean',
    txVfo,
    dualWatch: state?.dualWatch ?? false,
    mainSubTracking: state?.mainSubTracking ?? false,
  };
}

/* ── RF Front End ────────────────────────────────────────────── */

export interface PreOption {
  value: number;
  label: string;
}

export interface RfFrontEndProps {
  rfGain: number;
  squelch: number;
  att: number;
  pre: number;
  digiSel: boolean;
  ipPlus: boolean;
  rfGainAvailable: boolean;
  squelchAvailable: boolean;
  attAvailable: boolean;
  preAvailable: boolean;
  digiSelAvailable: boolean;
  ipPlusAvailable: boolean;
  attValues: number[];
  attLabels: Record<string, string>;
  preValues: number[];
  preOptions: PreOption[];
  showRfGain: boolean;
  showSquelch: boolean;
  showAtt: boolean;
  showPre: boolean;
  preDisabled: boolean;
  preDisabledReason: string;
  showDigiSel: boolean;
  showIpPlus: boolean;
}

// MOR-1529: exported so `AmberCockpit`/`AmberScope` (amber-lcd skin) can
// resolve their read-only preamp status token from the same profile-declared
// `[preamp.labels]` data this file already uses for `toRfFrontEndProps`'
// `preOptions`, instead of duplicating (or worse, re-hardcoding) the
// fallback logic.
export function formatPreLabel(level: number, labels: Record<string, string>): string {
  const key = String(level);
  if (key in labels) return labels[key];
  return level === 0 ? 'OFF' : `P${level}`;
}

export function toRfFrontEndProps(
  state: ServerState | null,
  caps: Capabilities | null,
): RfFrontEndProps {
  const rx = state ? activeRx(state) : null;
  const attValues = caps?.attValues ?? [0, 6, 12, 18];
  const attLabels = caps?.attLabels ?? {};
  // MOR-1409 A11: an unknown/unobserved preamp capability must not present a
  // fabricated 3-level [0, 1, 2] IC-7300-shaped catalog — an X6200 profile
  // (declared [0, 1], no P.AMP2 stage) would otherwise get an invented
  // option it can't honor. Mirrors `toAgcProps`'s `agcModes: caps?.agcModes
  // ?? []` (MOR-1523 R1: this was the last un-converted twin of that fix).
  // MOR-6247: a radio whose preamp command addresses a band group offers
  // only the steps of the group holding the active receiver's tuned
  // frequency; every other radio keeps the radio-wide catalog.
  const { values: preValues, labels: preLabels } = preampChoicesFor(caps, rx?.freqHz);
  const rfGainAvailable = activeFieldShown(state, 'rfGain');
  const squelchAvailable = activeFieldShown(state, 'squelch');
  const attAvailable = activeFieldShown(state, 'att');
  const preAvailable = activeFieldShown(state, 'preamp');
  const digiSelAvailable = activeFieldAvailable(state, 'digisel');
  const ipPlusAvailable = activeFieldAvailable(state, 'ipplus');
  // IC-7610 hardware mutex: PREAMP and DIGI-SEL are mutually exclusive — the radio
  // ignores a PREAMP set while DIGI-SEL is ON. Mirror the radio by disabling the PRE
  // control so it does not light optimistically (MOR-479). Sourced from the profile
  // rule rigs/ic7610.toml [[rules]] kind="disables" when_active="digisel"
  // disables=["preamp"]; targeted here rather than plumbed through capabilities
  // (rules are not yet serialized to the client).
  const preDisabled = rx?.digisel ?? false;
  return {
    rfGain: rx?.rfGain ?? 1.0,
    squelch: rx?.squelch ?? 0,
    att: rx?.att ?? 0,
    digiSel: rx?.digisel ?? false,
    ipPlus: rx?.ipplus ?? false,
    pre: rx?.preamp ?? 0,
    rfGainAvailable,
    squelchAvailable,
    attAvailable,
    preAvailable,
    digiSelAvailable,
    ipPlusAvailable,
    attValues,
    attLabels,
    preValues,
    preOptions: preValues.map((value) => ({
      value,
      label: formatPreLabel(value, preLabels),
    })),
    showRfGain: hasCap(caps, 'rf_gain') && rfGainAvailable,
    showSquelch: hasCap(caps, 'squelch') && squelchAvailable,
    showAtt: hasCap(caps, 'attenuator') && attAvailable,
    showPre: hasCap(caps, 'preamp') && preAvailable,
    preDisabled,
    preDisabledReason: preDisabled ? 'DIGI-SEL is ON — turn it off to use the preamp' : '',
    showDigiSel: hasCap(caps, 'digisel') && digiSelAvailable,
    showIpPlus: hasCap(caps, 'ip_plus') && ipPlusAvailable,
  };
}

/* ── Filter ──────────────────────────────────────────────────── */

/** Whether the CURRENT mode has twin PBT, given the radio's published filter
 *  table. Twin PBT belongs to the mode, not only to the radio: the IC-7300
 *  Advanced Manual p.40 heads its Twin PBT section "SSB, CW, RTTY and AM
 *  modes", and the profile says which by declaring `pbtStepHz` per mode.
 *
 *  Two absences have to be told apart, and conflating them is the whole reason
 *  this is a function rather than one `!== undefined`:
 *
 *  - a payload where SOME mode declares a step and this one does not — the
 *    radio has no twin PBT here, so the controls go away;
 *  - a payload where NO mode declares one — an older server that does not
 *    publish the field at all. Reading that as "no PBT anywhere" would take the
 *    controls away from a radio that has them, so the radio-wide capability
 *    decides, exactly as it did before the field existed.
 *
 *  The second case is not hypothetical: the captured IC-7300 capabilities
 *  fixture in `adapters/__tests__/fixtures/` predates the field.
 *
 *  Exported for `adapters/radio-view-model-adapter.ts`, which gates the
 *  view-model's PBT structure on the same distinction — one definition, shared
 *  (MOR-2497). */
export function modeHasTwinPbt(
  caps: Capabilities | null,
  modeConfig: FilterModeConfig | null,
): boolean {
  if (modeConfig?.pbtStepHz !== undefined) return true;
  const published = Object.values(caps?.filterConfig ?? {});
  const anyModeDeclares = published.some((entry) => entry?.pbtStepHz !== undefined);
  return !anyModeDeclares;
}

/**
 * The mode rule with the NARROW-selected table published as `table`
 * (MOR-4434): while the OBSERVED narrow state is on and the rule declares
 * a non-empty `narrowTable`, the SH codes map through that table instead
 * of the wide one — the same selection the backend write path makes, so
 * bounds, choices, quantization, validation and commit can keep reading
 * `table` and never disagree about which widths the radio accepts.
 * `false`, `null` or `undefined` narrow keeps the wide table — exactly
 * today's behavior for every radio without narrow data and for every
 * unobserved or stale narrow reading (callers pass `null` for stale via
 * `isFieldFreshlyObserved`, MOR-4434). Returns the declared entry itself
 * unless the narrow table is actually selected, so unchanged cases keep
 * the identical object reference. The selected table also resolves the
 * explicit bounds: a rule carrying wide-table `minHz`/`maxHz` beside its
 * narrow variant would otherwise fail every table-consumer validity check
 * (`validResolvedFilterWidth`, `normalizeFilterRule` reject a table whose
 * endpoints differ from the explicit bounds).
 */
function activeFilterTableConfig(
  config: FilterModeConfig,
  narrow: boolean | null | undefined,
): FilterModeConfig {
  if (narrow !== true || !config.narrowTable || config.narrowTable.length === 0) return config;
  const table = [...config.narrowTable];
  return { ...config, table, minHz: table[0], maxHz: table[table.length - 1] };
}

export function resolveFilterModeConfig(
  caps: Capabilities | null,
  mode: string | undefined,
  dataMode: number | undefined,
  narrow?: boolean | null,
): FilterModeConfig | null {
  const filterConfig = caps?.filterConfig;
  const normalizedMode = mode?.toUpperCase();
  const candidates: string[] = [];

  if (normalizedMode) {
    if ((dataMode ?? 0) > 0) {
      candidates.push(`${normalizedMode}-D`);
    }
    candidates.push(normalizedMode);
    if (normalizedMode === 'USB' || normalizedMode === 'LSB') {
      if ((dataMode ?? 0) > 0) {
        candidates.push('SSB-D');
      }
      candidates.push('SSB');
    }
    if (normalizedMode === 'CW-R') {
      candidates.push('CW');
    }
    if (normalizedMode === 'RTTY-R') {
      candidates.push('RTTY');
    }
  }

  for (const candidate of candidates) {
    const config = filterConfig?.[candidate];
    if (config) {
      return activeFilterTableConfig(config, narrow);
    }
  }
  return null;
}

export interface FilterProps {
  currentMode: string;
  currentFilter: number | null;
  /** Filter shape (0 SHARP / 1 SOFT), or `null` while the `filterShape`
   *  field is unobserved — never the fabricated SHARP the old `?? 0`
   *  lit (MOR-2978). */
  filterShape: number | null;
  hasFilterShape: boolean;
  /**
   * MOR-5172 review round: whether the radio has a REAL `set_filter_width`
   * command of its own (the write-side `filter_width` tag). Read-only
   * radios (G7250, X6200) carry the `filter_width_readback` tag but not
   * this one — `FilterPanel.svelte` gates its width slider, preset
   * sliders and reset paths on this flag while the BW readout keeps
   * showing the observed reading. Same shape as `hasFilterShape` above.
   */
  hasFilterWidth: boolean;
  filterLabels: string[];
  filterWidth: number;
  /** MOR-3677: the Hz-less width display states the legacy sidebar names
   *  instead of going blank — `'radio-default'` (the radio's own mode
   *  default, CAT code 000), `'narrow'` (NARROW owns the passband), or
   *  `null` (a normal Hz reading or an unobserved width). NARROW wins over
   *  the flag, mirroring the semantic derivation's precedence. */
  filterWidthState: 'radio-default' | 'narrow' | null;
  filterWidthMin: number;
  filterWidthMax: number;
  filterConfig: FilterModeConfig | null;
  ifShift: number;
  /**
   * The IF-shift control's display domain from the profile's
   * `controls.if_shift` entry (MOR-1681), or null when the radio publishes
   * nothing usable — `FilterPanel.svelte` keeps its own per-branch
   * today-behaviour constants for that case.
   */
  ifShiftDomain: ControlDisplayDomain | null;
  hasIfShift: boolean;
  hasPbt: boolean;
  /** PBT edge readings in Hz on the measured lattice, or `null` when none
   *  converts — no step for the mode (FM), an unobserved filter width, or a
   *  legacy payload that publishes no `pbtStepHz`. Never a value fabricated
   *  off the retired fixed +/-1200 scale (MOR-2497). */
  pbtInner: number | null;
  pbtOuter: number | null;
  /** The measured twin-PBT slider domain at the observed width and the
   *  mode's step (`measuredPbtDisplayDomain`, MOR-2497), or `null` when no
   *  lattice forms — `FilterPanel.svelte` then keeps its own explicit
   *  today-behaviour constants, the same fallback contract `ifShiftDomain`
   *  established (MOR-1681). */
  pbtDomain: ControlDisplayDomain | null;
}

export function toFilterProps(
  state: ServerState | null,
  caps: Capabilities | null,
): FilterProps {
  const rx = state ? activeRx(state) : null;
  // MOR-2513: an unobserved mode/dataMode (null) resolves no config.
  // MOR-4434: the freshly observed narrow state selects the mode's active
  // table — unobserved or stale narrow keeps the wide table, exactly as
  // before, and exactly as the backend's admission hint does.
  const narrow = activeFreshNarrow(state, rx?.narrow);
  const filterConfig = resolveFilterModeConfig(caps, rx?.mode ?? undefined, rx?.dataMode ?? undefined, narrow);
  // MOR-2497: PBT reads in Hz on the measured lattice — the mode's declared
  // step and the OBSERVED filter width — through the one derivation both
  // control surfaces share (`measuredPbtDisplayDomain`). No lattice (no step
  // for this mode, an unobserved width, a legacy payload) means no reading
  // and no domain, never the retired fabricated +/-1200 conversion.
  const pbtStepHz = filterConfig?.pbtStepHz;
  const pbtWidthHz = rx?.filterWidth;
  const pbtDomain = pbtStepHz !== undefined && typeof pbtWidthHz === 'number'
    ? measuredPbtDisplayDomain(pbtWidthHz, pbtStepHz)
    : null;
  const pbtHz = (raw: number | undefined): number | null => (
    raw === undefined || pbtStepHz === undefined || typeof pbtWidthHz !== 'number'
      ? null
      : measuredPbtRawToHz(raw, pbtWidthHz, pbtStepHz)
  );
  const pbtInner = pbtHz(rx?.pbtInner ?? undefined);
  const pbtOuter = pbtHz(rx?.pbtOuter ?? undefined);
  return {
    // MOR-1409 A11: no fabricated USB / three-filter FIL1-FIL3 catalog
    // stand-in. `filterLabels` is a capability-derived choice set (like
    // `toAgcProps`'s `agcModes`) — unknown capabilities means an empty, not
    // invented, catalog.
    //
    // MOR-1409 A12 (adjudication 5245697359, Core #2317): `filterWidth` no
    // longer fabricates a 2400 Hz stand-in. A11 deferred this fix — a NaN
    // sentinel renders as the literal "NaNkHz" in FilterPanel.svelte's BW
    // readout (:207) and settings modal (:299) — a formatted-display
    // consumer, not a comparison consumer like `findActiveBand`. A12 is
    // granted FilterPanel.svelte as a fourth production file specifically
    // to add the consumer-boundary guard (`formatWidthDisplay`'s
    // `Number.isFinite` check), so the fabricated default can now be
    // removed here. See its `toAudioSpectrumProps` twin below.
    currentMode: rx?.mode ?? '',
    // MOR-2683: an unread filter projects `null`, never filter 1 — a
    // consumer that lights the current filter must light no choice for a
    // reading that never arrived (`null` never equals a real 1-based
    // filter index). Arithmetic consumers must guard on `!= null`
    // (FilterPanel.svelte's `visibleWidths`).
    currentFilter: rx?.filter ?? null,
    // MOR-2978: the SHARP/SOFT keys stay rendered while `hasFilterShape`
    // holds (capability), so the props must carry knownness — gated exactly
    // like `toAgcProps`' `agcMode`.
    filterShape: activeFieldAvailable(state, 'filterShape') ? (rx?.filterShape ?? null) : null,
    // MOR-1503: whether the radio has a REAL filter_shape command of its
    // own (Icom family, e.g. IC-7300). The FTX-1 declares no
    // `filter_shape` capability, so FilterPanel.svelte uses THIS flag to
    // decide whether to show the SHARP/SOFT shape buttons — a
    // capability-absent radio gets the section hidden instead of dead
    // buttons commanding a control the radio does not have (same class
    // as MOR-1494's IF-shift row).
    hasFilterShape: hasCap(caps, 'filter_shape'),
    // MOR-5172 review round: the width WRITE gate — the write-side
    // `filter_width` tag, never the read-side `filter_width_readback`
    // tag the width READING follows.
    hasFilterWidth: hasCap(caps, 'filter_width'),
    filterLabels: caps?.filters ?? [],
    filterWidth: rx?.filterWidth ?? Number.NaN,
    // MOR-3677: both leaves are gated on their own field availability, the
    // same `isFieldAvailable` signal `filterShape` above uses. The
    // `filterWidthRadioDefault` leaf arrives with PR1's backend; until then
    // the defensive optional read finds nothing and only `narrow` can name
    // itself — this panel degrades honestly when PR2 merges alone.
    filterWidthState: activeFieldAvailable(state, 'narrow') && rx?.narrow === true
      ? 'narrow'
      : activeFieldAvailable(state, 'filterWidthRadioDefault')
        && (rx as { filterWidthRadioDefault?: boolean | null } | null | undefined)
          ?.filterWidthRadioDefault === true
        ? 'radio-default'
        : null,
    filterWidthMin:
      filterConfig?.minHz ??
      filterConfig?.table?.[0] ??
      caps?.filterWidthMin ??
      50,
    filterWidthMax:
      filterConfig?.maxHz ??
      (filterConfig?.table?.length
        ? filterConfig.table[filterConfig.table.length - 1]
        : undefined) ??
      caps?.filterWidthMax ??
      9999,
    filterConfig,
    ifShift: hasCap(caps, 'if_shift')
      ? (rx?.ifShift ?? 0)
      : (pbtInner !== null && pbtOuter !== null ? deriveIfShift(pbtInner, pbtOuter) : 0),
    // MOR-1681: the IF-shift range/step come from the profile's published
    // `controls.if_shift` entry when usable; the legacy fallback step is
    // the family's today UI step (25 Hz, the semantic row and non-table
    // panel rows). Null keeps FilterPanel on its own constants.
    ifShiftDomain: controlDisplayDomain(caps?.controls?.if_shift, 25),
    // MOR-1494: whether the radio has a REAL if_shift command of its own.
    // Icom radios (PBT only, e.g. IC-7300) declare no `if_shift` capability
    // at all — `ifShift` above still computes a PBT-derived display value
    // for consumers that want it, but FilterPanel.svelte uses THIS flag to
    // decide whether to show the IF-shift control, so a capability-absent
    // radio gets the row hidden instead of a permanently-disabled control
    // with a synthetic reading (PBT Inner/Outer are the real controls there).
    hasIfShift: hasCap(caps, 'if_shift'),
    // MOR-2497: twin PBT is a property of the MODE, not only of the radio.
    // The IC-7300 Advanced Manual p.40 heads its Twin PBT section "SSB, CW,
    // RTTY and AM modes", and the profile says so per mode by declaring a
    // `pbtStepHz` for the modes that have it and none for those that do not.
    // Gating on the radio-wide capability alone left the PBT controls live in
    // FM, where the radio has no passband tuning at all, so the panel offered
    // two controls that command nothing.
    hasPbt: hasCap(caps, 'pbt') && modeHasTwinPbt(caps, filterConfig),
    pbtInner,
    pbtOuter,
    pbtDomain,
  };
}

/* ── AGC ─────────────────────────────────────────────────────── */

export interface AgcProps {
  agcMode: number;
  agcModes: number[];
  agcLabels: Record<string, string>;
  hasAgc: boolean;
}

export function toAgcProps(
  state: ServerState | null,
  caps: Capabilities | null,
): AgcProps {
  const rx = state ? activeRx(state) : null;
  // MOR-1409 A11: an unobserved AGC field must not read back the MID (2)
  // default as if it had been confirmed — `agcMode` is gated on the same
  // field-availability check `hasAgc` already used to gate visibility, so
  // the two can no longer disagree about whether this value is real.
  const agcAvailable = activeFieldAvailable(state, 'agc');
  return {
    agcMode: agcAvailable ? (rx?.agc ?? Number.NaN) : Number.NaN,
    agcModes: caps?.agcModes ?? [],
    // MOR-1547: no fabricated IC-7610-shaped FAST/MID/SLOW dict when the
    // profile declares no agcLabels — `{}` lets `buildAgcOptions`
    // (agc-utils.ts) fall back to the honest raw mode number per-entry,
    // the same "no invented label" contract it already applies whenever a
    // caps-provided `agcLabels` is missing an individual entry.
    agcLabels: caps?.agcLabels ?? {},
    hasAgc: hasCap(caps, 'agc') && agcAvailable,
  };
}

/* ── RIT / XIT ───────────────────────────────────────────────── */

export interface RitXitProps {
  // MOR-1409 A12: no fabricated "off" reading for an unobserved RIT/XIT
  // state — `ritOn`/`ritTx` are real device state (like `mode`/`freqHz`),
  // not capability-availability flags. `ritActive`/`xitActive` keep their
  // `boolean` (not `boolean | null`) contract: `RitXitPanel.svelte`'s
  // `HardwareButton active={…}` prop is typed `boolean | undefined`, so
  // widening to `boolean | null` here breaks that (non-A12-owned)
  // consumer's compile — a fifth production file A12 is not granted. Both
  // fields stay gated on `hasRit`/`hasXit` (`RitXitPanel.svelte` never
  // renders a body for a cold/unsupported receiver regardless of this
  // field's raw value — plan §5), and `false` is the conservative/off
  // reading, the same non-fabrication class as `toCwProps`' internal
  // `mode ?? 'USB'` gate literal (plan §7 LOW item) — never a
  // plausible-looking *on* reading no one confirmed. `ritOffset`/
  // `xitOffset` still fix to the standard `NaN` sentinel.
  //
  // MOR-1574: A12 above fixed the fabricated *default* but left NO
  // fieldStatus gate at all — a radio that declares the `rit`/`xit`
  // capability but has never actually reported `ritOn`/`ritFreq`/`ritTx`
  // (the live ic7300 fixture's exact shape) still passed `hasRit`/`hasXit`
  // on capability presence alone, so the conservative-`false` reading above
  // rendered as a CONFIRMED "RIT OFF" instead of an honest "unknown".
  // `hasRit`/`hasXit` now gate on field availability too, mirroring
  // `toAgcProps`' `hasAgc: hasCap(caps, 'agc') && agcAvailable` exactly —
  // `ritActive`/`xitActive` stay the same plain-boolean raw values (still
  // protected by the now-honest visibility gate, same as `digiSel`/
  // `ipPlus` in `toRfFrontEndProps`), and `ritOffset`/`xitOffset` fix to
  // `NaN` whenever their backing field is not available, same idiom as
  // `agcMode`.
  ritActive: boolean;
  ritOffset: number;
  xitActive: boolean;
  xitOffset: number;
  hasRit: boolean;
  hasXit: boolean;
  /** Whether `ritOn`/`ritTx` are honestly observed — the RIT/XIT keys expose
   *  the confirmed state and stay disabled until observed (MOR-2979). */
  ritKnown: boolean;
  xitKnown: boolean;
  /** The profile's reason while XIT has no effect in the radio's present state
   *  (MOR-6307): the key stays, greyed, and says why. */
  xitUnavailableReason?: string;
  /** Exact RIT control contract, when supplied by a normalized capability payload. */
  ritDomain: ControlDomain | null | undefined;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function validatedRitDomain(caps: Capabilities | null): ControlDomain | null | undefined {
  try {
    const controls = caps?.controls;
    if (controls === undefined) return undefined;
    if (!isRecord(controls)) return null;
    if (!Object.hasOwn(controls, 'rit')) return undefined;
    const candidate = controls.rit;
    if (!isRecord(candidate)) return null;
    const domain = candidate as ControlDomain;
    if (!['identity', 'linear', 'centered', 'lookup'].includes(domain.mapping)
      || !Number.isSafeInteger(domain.raw_origin)) return null;
    const display = decodeControlDomain(domain, domain.raw_origin);
    return display !== null && encodeControlDomain(domain, display) === domain.raw_origin ? domain : null;
  } catch {
    return null;
  }
}

export function toRitXitProps(
  state: ServerState | null,
  caps: Capabilities | null,
): RitXitProps {
  const ritOnAvailable = topFieldAvailable(state, 'ritOn');
  const ritFreqAvailable = topFieldAvailable(state, 'ritFreq');
  const ritTxAvailable = topFieldAvailable(state, 'ritTx');
  const xitUnavailableReason = !ritTxAvailable && getFieldStatus(state, 'ritTx')?.unavailableReason
    ? getFieldAvailabilityMessage(state, 'ritTx') ?? undefined : undefined;
  const props = {
    ritActive: state?.ritOn ?? false,
    ritOffset: ritFreqAvailable ? (state?.ritFreq ?? Number.NaN) : Number.NaN,
    xitActive: state?.ritTx ?? false,
    xitOffset: ritFreqAvailable ? (state?.ritFreq ?? Number.NaN) : Number.NaN,
    hasRit: hasCap(caps, 'rit') && ritOnAvailable,
    hasXit: hasCap(caps, 'xit') && (ritTxAvailable || xitUnavailableReason !== undefined),
    ...(xitUnavailableReason === undefined ? {} : { xitUnavailableReason }),
    // MOR-2979: the keys stay rendered while `hasRit`/`hasXit` hold, so the
    // props must carry knownness — available AND present, never the
    // collapsed `?? false`.
    ritKnown: ritOnAvailable && typeof state?.ritOn === 'boolean',
    xitKnown: ritTxAvailable && typeof state?.ritTx === 'boolean',
  };
  Object.defineProperty(props, 'ritDomain', {
    value: validatedRitDomain(caps),
    enumerable: false,
  });
  return props as RitXitProps;
}

/* ── Mode Panel ──────────────────────────────────────────────── */

export interface ModeProps {
  currentMode: string;
  modes: string[];
  /** Active receiver's DATA mode, or `null` while the `dataMode` field is
   *  unobserved — never the fabricated OFF the old `?? 0` lit (MOR-2978). */
  dataMode: number | null;
  hasDataMode: boolean;
  dataModeCount: number;
  dataModeLabels: Record<string, string>;
  /** Active DATA group's MOD-input source (IC-7610 enum, MOR-616); null until read. */
  modInputSource: number | null;
  /** Exact profile-declared MOD-input choices; empty when capability metadata is absent. */
  modInputChoices: readonly { readonly value: number; readonly label: string }[];
  /** Show the MOD-input control: data_mode cap + the active group has been observed. */
  hasModInput: boolean;
}

function profileModeLabel(mode: string | null | undefined): string {
  // MOR-2673: the unread sentinel is the empty string — never a real label.
  if (!mode) return '';
  return mode.replace(/_/g, '-');
}

export function toModeProps(
  state: ServerState | null,
  caps: Capabilities | null,
): ModeProps {
  const rx = state ? activeRx(state) : null;
  // MOR-616: surface the MOD-input source of the active receiver's DATA
  // group (data_mode 0→DATA OFF, 1→D1, 2→D2, 3→D3). The control uses
  // `isFieldRead` as its availability compatibility gate. The helper rejects
  // the three explicit absence values while preserving the legacy no-entry
  // fallback; it does not establish observation evidence.
  const dataMode = rx?.dataMode;
  // MOR-2978: the DATA keys stay rendered while `hasDataMode` holds (capability),
  // so the props must carry knownness — gated exactly like `toAgcProps`' `agcMode`.
  const dataModeAvailable = activeFieldAvailable(state, 'dataMode');
  const validDataGroup = Number.isSafeInteger(dataMode) && (dataMode as number) >= 0
    && (dataMode as number) <= (caps?.dataModeCount ?? -1);
  const modInputKey = validDataGroup ? modInputStateKey(dataMode as number) : null;
  const modInputChoices = caps?.dataModeInputs ?? [];
  const modInputSource = modInputKey === null ? null : state?.[modInputKey] ?? null;
  return {
    // MOR-1409 A11: no fabricated USB stand-in for an unobserved mode.
    // MOR-2508: the mode panel matches buttons by strict equality against the
    // profile labels (hyphen form). A store that still holds the CI-V enum
    // token ("PSK_R") must light the same button as "PSK-R".
    currentMode: profileModeLabel(rx?.mode),
    // MOR-1409 A12 (expanded mandate, adjudication 5245697359, Core #2317):
    // no fabricated 10-mode invented catalog. `modes` is a
    // capability-derived choice set — same convention as `toAgcProps`'
    // `agcModes`/`toFilterProps`' `filterLabels` — unknown capabilities
    // means an empty, not invented, catalog.
    modes: caps?.modes ?? [],
    dataMode: dataModeAvailable ? (rx?.dataMode ?? null) : null,
    hasDataMode: hasCap(caps, 'data_mode'),
    dataModeCount: caps?.dataModeCount ?? 0,
    dataModeLabels: caps?.dataModeLabels ?? { '0': 'OFF', '1': 'D1', '2': 'D2', '3': 'D3' },
    modInputSource: modInputChoices.some(option => option.value === modInputSource)
      ? modInputSource : null,
    modInputChoices,
    hasModInput:
      modInputsOffered(caps) && modInputChoices.length > 0 && modInputKey !== null
      && state !== null && isFieldRead(state, modInputKey),
  };
}

/* ── DSP Panel ───────────────────────────────────────────────── */

/**
 * Manual-notch readback (MOR-2475): the same source selection the
 * view-model adapter applies, shared by `toDspProps`,
 * `toAudioSpectrumProps`, and the DSP feedback adapter
 * (`panel-adapters.ts: getDspControlFeedback`), which must echo the same
 * field the value side reads. Where the radio publishes a
 * `manual_notch_freq` domain and the field's status is usable, the
 * reading is display units decoded from `manualNotchFreq`; otherwise the
 * raw `notchFilter` code, unchanged. A raw position the domain rejects
 * reads as 0 — these props shapes have no unknown state (`?? 0`
 * throughout). The domain is reported whenever the radio publishes a
 * usable one, independent of which source produced `notchFreq`; callers
 * emit it as an absent key when null. `source` names the field that
 * produced `notchFreq`.
 */
export function manualNotchReading(
  state: ServerState | null,
  caps: Capabilities | null,
): {
  notchFreq: number;
  notchFreqDomain: ControlDisplayDomain | null;
  source: 'manualNotchFreq' | 'notchFilter';
} {
  const rx = state ? activeRx(state) : null;
  const contract = resolveControlContract(caps, 'manual_notch_freq');
  const domain = contract.displayDomain;
  const raw = rx?.manualNotchFreq;
  const prefer = domain !== null
    && activeFieldAvailable(state, 'manualNotchFreq')
    && typeof raw === 'number';
  return {
    notchFreq: prefer ? contract.rawToDisplay(raw as number) ?? 0 : rx?.notchFilter ?? 0,
    notchFreqDomain: domain,
    source: prefer ? 'manualNotchFreq' : 'notchFilter',
  };
}

export interface DspProps {
  nrMode: number;
  nrLevel: number;
  nrLevelProjection: NrLevelProjection;
  nbActive: boolean;
  nbLevel: number;
  nbDepth: number;
  nbWidth: number;
  notchMode: 'off' | 'auto' | 'manual';
  notchFreq: number;
  /** The manual-notch control's published display domain
   *  (`controls.manual_notch_freq` through `resolveControlContract`), present
   *  only when the radio declares a usable one — consumers keep their own
   *  constants when the key is absent, mirroring the view-model adapter's
   *  `dsp.notchFreqDomain`. */
  notchFreqDomain?: ControlDisplayDomain;
  /** The manual notch width as read (`finiteValue` of the store's reading):
   *  `null` while unread — the panel lights no choice for it (MOR-2735). */
  manualNotchWidth: number | null;
  /** The active receiver publishes its `manual_notch_width`(-`_sub`) tag —
   *  the #3811 (MOR-2726) per-receiver declaration; `false` draws no width
   *  group at all (MOR-2735). */
  hasManualNotchWidth: boolean;
  agcTimeConstant: number;
  hasNr: boolean;
  hasNb: boolean;
  hasNbDepth: boolean;
  hasNbWidth: boolean;
  /** Slider/scale ceiling for NB level: 255 (IC-7610) or 10 (FTX-1 native). */
  nbLevelMax: number;
  /** Render NB level as a percent (IC-7610 0-255) vs. raw integer (FTX-1 0-10). */
  nbLevelPercent: boolean;
  hasNotch: boolean;
  hasAutoNotch: boolean;
  hasAgcTime: boolean;
  /** Whether `nb`/`nr`/`manualNotch`/`autoNotch` are honestly observed —
   *  the NB/NR/NOTCH/A-NOTCH keys expose the confirmed state and stay
   *  disabled until observed (MOR-2979). */
  nbKnown: boolean;
  nrKnown: boolean;
  manualNotchKnown: boolean;
  autoNotchKnown: boolean;
}

export function toDspProps(
  state: ServerState | null,
  caps: Capabilities | null,
): DspProps {
  const rx = state ? activeRx(state) : null;

  let notchMode: 'off' | 'auto' | 'manual' = 'off';
  if (rx?.autoNotch) notchMode = 'auto';
  else if (rx?.manualNotch) notchMode = 'manual';

  const nbAvailable = activeFieldAvailable(state, 'nb');
  const nrAvailable = activeFieldAvailable(state, 'nr');
  const nrLevelAvailable = activeFieldAvailable(state, 'nrLevel');
  const manualNotchAvailable = activeFieldAvailable(state, 'manualNotch');
  const autoNotchAvailable = activeFieldAvailable(state, 'autoNotch');
  // MOR-502: NB depth/width exist only on rigs that expose an nb_depth control
  // range (IC-7610). FTX-1 (native 0-10 NB) and X6200 (nb_level only) must not
  // render phantom depth/width controls.
  const nbDepthRange = caps?.controls?.nb_depth ?? null;
  const hasNbDepth = nbDepthRange !== null;
  // The NB-level scale follows the nb_level control range: a 0-255 range
  // (IC-7610) renders as a percent; its absence means the native 0-10 raw
  // scale (FTX-1) and the label shows the raw integer.
  const nbLevelRange = caps?.controls?.nb_level ?? null;
  const nbLevelPercent = nbLevelRange !== null;
  const nbLevelMax = nbLevelRange?.raw_max ?? 10;
  const { notchFreq, notchFreqDomain } = manualNotchReading(state, caps);
  // MOR-2735: the active receiver's width tag — the SAME per-receiver tag
  // decision the v3 view model uses after #3811 (MOR-2726,
  // `radio-view-model-adapter.ts`'s `manualNotchWidth`): `notch` alone is
  // not proof of a width control — the FTX-1 / TX-500 / X6100 / X6200
  // profiles declare no width field, so the server serves them no
  // `manual_notch_width` tag and the panel draws no group at all.
  const notchWidthTag = state !== null && activeReceiverKey(state) === 'sub'
    ? 'manual_notch_width_sub'
    : 'manual_notch_width';
  // MOR-498: the store holds the wire value (IC-7610 raw 0-9, display 1-10);
  // the conversion comes from the published `controls.nb_depth` domain
  // through the shared contract. A radio publishing none (the `hasNbDepth`
  // gate below already hides the control) resolves to the empty contract and
  // gets no fabricated 1-10 reading.
  const nbDepthContract = resolveControlContract(caps, 'nb_depth');
  return {
    nrMode: rx?.nr ? 1 : 0,
    // MOR-490: store holds the raw 0-255 wire value; the slider is 0-15.
    nrLevel: nrRawToDisplay(rx?.nrLevel ?? 0),
    nrLevelProjection: projectNrLevel(caps, rx?.nrLevel, nrLevelAvailable),
    nbActive: rx?.nb ?? false,
    nbLevel: rx?.nbLevel ?? 0,
    nbDepth: nbDepthContract.rawToDisplay(state?.nbDepth ?? 0) ?? 0,
    nbWidth: state?.nbWidth ?? 0,
    notchMode,
    // notchFilter (MOR-1548): reclassified receiver-scoped.
    notchFreq,
    ...(notchFreqDomain !== null ? { notchFreqDomain } : {}),
    // MOR-2735: an unread width is the store's null through `finiteValue`
    // (the ONE unread rule, `$lib/primitives/reading-text.ts`) — the panel
    // lights no choice for it, never a made-up WIDE.
    manualNotchWidth: finiteValue(rx?.manualNotchWidth),
    agcTimeConstant: rx?.agcTimeConstant ?? 0,
    hasNr: hasCap(caps, 'nr') && nrAvailable,
    hasNb: hasCap(caps, 'nb') && nbAvailable,
    hasNbDepth,
    hasNbWidth: hasNbDepth,
    nbLevelMax,
    nbLevelPercent,
    hasNotch: (hasCap(caps, 'notch') || caps === null) && manualNotchAvailable,
    hasAutoNotch: (hasCap(caps, 'notch') || caps === null) && autoNotchAvailable,
    hasAgcTime: activeFieldAvailable(state, 'agcTimeConstant'),
    hasManualNotchWidth: hasCap(caps, 'notch') && hasCap(caps, notchWidthTag),
    // MOR-2979: the keys stay rendered while the `has*` gates hold, so the
    // props must carry knownness — available AND present, never the
    // collapsed `?? false` / `? 1 : 0` / `'off'`.
    nbKnown: nbAvailable && typeof rx?.nb === 'boolean',
    nrKnown: nrAvailable && typeof rx?.nr === 'boolean',
    manualNotchKnown: manualNotchAvailable && typeof rx?.manualNotch === 'boolean',
    autoNotchKnown: autoNotchAvailable && typeof rx?.autoNotch === 'boolean',
  };
}

/* ── TX Panel ────────────────────────────────────────────────── */

export interface TxProps {
  rfPower: number;
  /** Scale of the RF power slider (MOR-3634): range and watts label for the
   *  band the active receiver is on; the unchanged scale when unknown. */
  rfPowerScale: RfPowerScale;
  atuActive: boolean;
  atuTuning: boolean;
  voxActive: boolean;
  compActive: boolean;
  compLevel: number;
  monActive: boolean;
  monLevel: number;
  hasTx: boolean;
  hasTuner: boolean;
  hasMonitor: boolean;
  /** VOX/COMP capability gates (capability only) — the keys stay rendered
   *  while held and expose knownness via `voxAvailable`/`compAvailable`,
   *  staying disabled until observed (MOR-2979). */
  hasVox: boolean;
  hasComp: boolean;
  rfPowerAvailable: boolean;
  micGainAvailable: boolean;
  atuAvailable: boolean;
  voxAvailable: boolean;
  compAvailable: boolean;
  compLevelAvailable: boolean;
  monAvailable: boolean;
  monLevelAvailable: boolean;
  driveGainAvailable: boolean;
}

const isPositiveNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value > 0;

/**
 * Scale of the RF power slider (MOR-3634) from the band the active receiver is
 * on (`caps.txBands[].maxPowerW`) and how the radio scales its level
 * (`caps.powerUnit`, the radio's `native_power_unit`):
 *
 * - `watts` (Yaesu CAT): the level is a fraction of the flat maximum, so the
 *   band maximum IS the slider range: `max = bandMax / flat` (needs `maxPowerW`).
 *   The label stays a percentage.
 * - `raw_255` (Icom): the level is already a percentage of the CURRENT band's
 *   rated maximum, so the range stays full and the band maximum is the label:
 *   watts shown = level x band maximum.
 *
 * The unchanged scale (full range, percent label) when no band declares a
 * maximum, the radio did not say how its level is scaled, or the active
 * receiver's frequency is unobserved or outside every band.
 *
 * This is the slider's scale only. The value the user sets is sent as chosen
 * (`makeTxHandlers().onRfPowerChange`): nothing here clamps or rescales it.
 */
export function rfPowerScale(
  state: ServerState | null,
  caps: Capabilities | null,
): RfPowerScale {
  if (!state || !caps?.txBands || !activeFieldAvailable(state, 'freqHz')) {
    return FULL_RF_POWER_SCALE;
  }
  const freqHz = activeRx(state)?.freqHz;
  if (typeof freqHz !== 'number' || !Number.isFinite(freqHz)) return FULL_RF_POWER_SCALE;
  const band = caps.txBands.find(({ start, end }) => freqHz >= start && freqHz <= end);
  const bandMax = band?.maxPowerW;
  if (!isPositiveNumber(bandMax)) return FULL_RF_POWER_SCALE;
  if (caps.powerUnit === 'raw_255') return { max: 1, wattsAtFull: bandMax };
  if (caps.powerUnit === 'watts' && isPositiveNumber(caps.maxPowerW)) {
    return { max: Math.min(1, bandMax / caps.maxPowerW), wattsAtFull: null };
  }
  return FULL_RF_POWER_SCALE;
}

export function toTxProps(
  state: ServerState | null,
  caps: Capabilities | null,
): TxProps {
  // MOR-2855: `txActive` (and its `txActiveAvailable` gate) are gone — TX
  // truth is the managed TX snapshot (invariant R9), never the `state.ptt`
  // echo these fields projected.
  const rfPowerAvailable = topFieldAvailable(state, 'powerLevel');
  const micGainAvailable = topFieldAvailable(state, 'micGain');
  const atuAvailable = topFieldAvailable(state, 'tunerStatus');
  const voxAvailable = topFieldAvailable(state, 'voxOn');
  const compAvailable = topFieldAvailable(state, 'compressorOn');
  const compLevelAvailable = topFieldAvailable(state, 'compressorLevel');
  const monAvailable = topFieldAvailable(state, 'monitorOn');
  const monLevelAvailable = topFieldAvailable(state, 'monitorGain');
  const driveGainAvailable = topFieldAvailable(state, 'driveGain');
  return {
    // MOR-2658: finishes the deferred A12 rfPower fix — an unreported
    // level is `NaN` (this file's non-fabricating sentinel), never the
    // plausible-looking 0.5 the TxPanel/mobile consumers printed as 50%.
    rfPower: state?.powerLevel ?? Number.NaN,
    rfPowerScale: rfPowerScale(state, caps),
    atuActive: (state?.tunerStatus ?? 0) > 0,
    atuTuning: (state?.tunerStatus ?? 0) === 2,
    voxActive: state?.voxOn ?? false,
    compActive: state?.compressorOn ?? false,
    // MOR-2683: finishes the deferred A12 family for the two levels that
    // reach the screen (TxPanel.svelte's COMP/MON buttons, the amber faces'
    // PROC chip) — an unreported level is `Number.NaN` (this file's
    // non-fabricating sentinel, as `rfPower` in MOR-2658), never a
    // plausible-looking 0 / 128. Consumers guard on finiteness and render
    // the bare key.
    compLevel: state?.compressorLevel ?? Number.NaN,
    monActive: state?.monitorOn ?? false,
    monLevel: state?.monitorGain ?? Number.NaN,
    hasTx: caps?.tx ?? false,
    hasTuner: hasCap(caps, 'tuner') && atuAvailable,
    hasMonitor: hasCap(caps, 'monitor') && monAvailable,
    // MOR-2979: capability-only gates (like `ModeProps.hasDataMode`) — the
    // VOX/COMP keys stay rendered while held, disabled until observed.
    hasVox: hasCap(caps, 'vox'),
    hasComp: hasCap(caps, 'compressor'),
    rfPowerAvailable,
    micGainAvailable,
    atuAvailable,
    voxAvailable,
    compAvailable,
    compLevelAvailable,
    monAvailable,
    monLevelAvailable,
    driveGainAvailable,
  };
}

/* ── CW Panel ────────────────────────────────────────────────── */

export interface CwProps {
  cwPitch: number;
  keySpeed: number;
  /**
   * MOR-2729 (review 2026-09-27): an unread break-in stays `number | null` —
   * `null`, never the fabricated 0 that lights the OFF choice.
   */
  breakIn: number | null;
  apfMode: number;
  // `twinPeak` keeps its `boolean` (not `boolean | null`) contract — see
  // `toRitXitProps`' header comment: `CwPanel.svelte`'s `HardwareButton
  // active={…}` prop is typed `boolean | undefined`, so widening breaks a
  // non-A12-owned consumer's compile. `false` is the conservative "off"
  // reading; `CwPanel.svelte` is gated on `hasCw` regardless.
  twinPeak: boolean;
  currentMode: string;
  apfDisabled: boolean;
  tpfDisabled: boolean;
  wpm: number;
  breakInActive: boolean;
  breakInDelay: number;
  sidetonePitch: number;
  sidetoneLevel: number;
  reversePaddle: boolean;
  // MOR-1409 A12: `keyerType` removed entirely (was `keyerType: 0`,
  // hardcoded, not even `??`-guarded). No `ServerState` field backs it and
  // no production `.svelte` consumer reads `CwProps.keyerType` — dead
  // output, deleted rather than sentineled (plan §3.3/§5).
  hasCw: boolean;
  hasBreakIn: boolean;
  hasApf: boolean;
  hasTwinPeak: boolean;
  /**
   * MOR-2729: the profile-declared break-in choices the panel's buttons
   * must draw — `[]` when the radio declares no break-in domain (X6100,
   * X6200) or publishes the field absence-treated as `[]`; no control at
   * all either way.
   */
  breakInChoices: readonly BreakInChoice[];
  autoTuneAvailable: boolean;
  /**
   * The pitch control's display domain from the profile's `controls.cw_pitch`
   * entry (MOR-1682), or null when the radio publishes nothing usable —
   * `CwPanel.svelte` keeps its own 300/900/5 constants for that case.
   */
  cwPitchDomain: ControlDisplayDomain | null;
  /**
   * The key-speed control's display domain from the profile's
   * `controls.key_speed` entry (MOR-2475 F1), derived exactly like
   * `cwPitchDomain` above it; null when the radio publishes nothing
   * usable — `CwPanel.svelte` keeps its own 6/48/1 constants for that case.
   */
  keySpeedDomain: ControlDisplayDomain | null;
  /**
   * The delays, in ms, that the profile's `controls.break_in_delay` entry
   * lists (MOR-6253), or null when it publishes none; `CwPanel.svelte` then
   * keeps the 0..255 percent slider.
   */
  breakInDelaySteps: readonly number[] | null;
}

export function toCwProps(
  state: ServerState | null,
  caps: Capabilities | null,
): CwProps {
  const rx = state ? activeRx(state) : null;
  const mode = rx?.mode ?? 'USB';
  // Mode-gated CW filters (MOR-492): APF (Audio Peak Filter) is only meaningful
  // in CW/CW-R; TPF (Twin Peak Filter) only in RTTY/RTTY-R. Disable the control
  // outside its mode so it greys out and no-ops — mirrors the MOR-479 preamp
  // mutex. Includes the -R reverse variants in both predicates.
  const apfDisabled = !(mode === 'CW' || mode === 'CW-R');
  const tpfDisabled = !(mode === 'RTTY' || mode === 'RTTY-R');
  return {
    // MOR-1409 A12: no fabricated 600 Hz pitch / 12 wpm keying speed / 128
    // sidetone-level stand-ins for an unobserved CW receiver.
    cwPitch: state?.cwPitch ?? Number.NaN,
    keySpeed: state?.keySpeed ?? Number.NaN,
    // MOR-2729: `null` is the unread sentinel — a comparison consumer can
    // never light a choice for a reading that never arrived.
    breakIn: state?.breakIn ?? null,
    apfMode: rx?.apfTypeLevel ?? 0,
    twinPeak: rx?.twinPeakFilter ?? false,
    currentMode: mode,
    apfDisabled,
    tpfDisabled,
    wpm: state?.keySpeed ?? Number.NaN,
    breakInActive: (state?.breakIn ?? 0) > 0,
    breakInDelay: state?.breakInDelay ?? 0,
    sidetonePitch: state?.cwPitch ?? Number.NaN,
    sidetoneLevel: state?.monitorGain ?? Number.NaN,
    reversePaddle: (state?.dashRatio ?? 0) < 0,
    hasCw: hasCap(caps, 'cw'),
    hasBreakIn: hasCap(caps, 'break_in'),
    hasApf: hasCap(caps, 'apf'),
    hasTwinPeak: hasCap(caps, 'twin_peak'),
    // MOR-2729: absent === empty === no break-in control (X6100, X6200).
    breakInChoices: caps?.breakInChoices ?? [],
    autoTuneAvailable: hasCap(caps, 'cw')
      && hasCap(caps, 'audio')
      && caps?.audioFftAvailable === true,
    cwPitchDomain: controlDisplayDomain(caps?.controls?.cw_pitch, 5),
    keySpeedDomain: controlDisplayDomain(caps?.controls?.key_speed, 1),
    breakInDelaySteps: controlDisplaySteps(caps, 'break_in_delay'),
  };
}

/* ── Meter Panel ─────────────────────────────────────────────── */

export interface MeterProps {
  sValue: number;
  signal: number;
  rfPower: number;
  swr: number;
  alc: number;
  comp: number;
  vd: number;
  id: number;
  hasTx: boolean;
}

export function toMeterProps(
  state: ServerState | null,
  caps: Capabilities | null,
): MeterProps {
  const rx = state ? activeRx(state) : null;
  // MOR-1409 A12: no fabricated zero-meter reading for an unobserved
  // receiver — a real S0/zero-power/zero-SWR reading is indistinguishable
  // from "never read" without this fix.
  return {
    sValue: rx?.sMeter ?? Number.NaN,
    signal: rx?.sMeter ?? Number.NaN,
    rfPower: state?.powerMeter ?? Number.NaN,
    swr: state?.swrMeter ?? Number.NaN,
    alc: state?.alcMeter ?? Number.NaN,
    comp: state?.compMeter ?? Number.NaN,
    vd: state?.vdMeter ?? Number.NaN,
    id: state?.idMeter ?? Number.NaN,
    hasTx: caps?.tx ?? false,
  };
}

/* ── RX Audio Panel ──────────────────────────────────────────── */

export interface RxAudioProps {
  monitorMode: 'local' | 'live' | 'mute';
  afLevel: number;
  /**
   * MOR-6872: whether the active receiver's radio AF level carries an
   * observed reading (the shared `isActiveRadioAfObserved` check). The
   * level above keeps its public panel-prop contract — the stored value,
   * `NaN` only with no state at all — and the panel reads this flag only
   * for its "AF is zero" hint, so an unobserved stored 0 never poses as
   * radio silence.
   */
  afLevelObserved: boolean;
  /** Radio AF-level control capability; independent from browser live audio. */
  hasAfLevel: boolean;
  hasLiveAudio: boolean;
  /** Audio-WS connection health — used to render a "link lost" indicator. */
  isAudioConnected: boolean;
  /** Capability flag — gates the dual-receiver routing sub-control. */
  hasDualReceiver: boolean;
  /** Dual-receiver audio ROUTING is its own capability
   *  (`lan_dual_rx_audio_routing`, IC-7610 only today) — `dual_rx` alone
   *  (e.g. the FTX-1) must not mount a routing control whose values the
   *  server will never accept or report (MOR-2527). */
  hasAudioRouting: boolean;
}

export interface AudioUiState {
  muted: boolean;
  rxEnabled: boolean;
  volume: number;
}

export function toRxAudioProps(
  state: ServerState | null,
  caps: Capabilities | null,
  audioState: AudioUiState,
  audioConnected: boolean,
): RxAudioProps {
  const rx = state ? activeRx(state) : null;
  const hasLiveAudio = hasCap(caps, 'audio');
  const hasAfLevel = hasCap(caps, 'af_level') || hasLiveAudio;
  // MOR-2583: monitor MUTE lives on the server and survives a page reload,
  // while the client-side `muted` flag does not — so the server's word wins.
  // A payload without `monitorMute` (older server) keeps today's behaviour.
  const monitorMode = state?.monitorMute?.on === true || audioState.muted
    ? 'mute'
    : audioState.rxEnabled && hasLiveAudio
      ? 'live'
      : 'local';
  // MOR-1409 A12: no fabricated 0.5 normalized AF-level stand-in for an
  // unobserved receiver in local mode. `RxAudioPanel.svelte` (this field's
  // only production consumer) is gated on `hasAfLevel || hasLiveAudio`.
  // MOR-6872: the silence hint's freshness input is the `afLevelObserved`
  // flag below, not the level — the level keeps its stored value so the
  // panel-prop contract (`host-listening.isolated.test.ts`) holds.
  const afLevel =
    monitorMode === 'live'
      ? audioState.volume / 100
      : (rx?.afLevel ?? Number.NaN);
  const hasDualReceiver = caps?.capabilities?.includes('dual_rx') ?? false;
  const hasAudioRouting = hasCap(caps, 'lan_dual_rx_audio_routing');
  return {
    monitorMode,
    afLevel,
    afLevelObserved: isActiveRadioAfObserved(state),
    hasAfLevel,
    hasLiveAudio,
    isAudioConnected: audioConnected,
    hasDualReceiver,
    hasAudioRouting,
  };
}

/* ── Band Selector ───────────────────────────────────────────── */

export interface BandSelectorProps {
  currentFreq: number;
}

export function toBandSelectorProps(
  state: ServerState | null,
): BandSelectorProps {
  // MOR-1409 A11: `BandSelector.svelte` (unowned by any gate in the
  // program — see the A11 re-anchor plan §4) feeds this straight into
  // `findActiveBand(currentFreq, freqRanges)` to highlight a HAM band tab.
  // Never a fixed 20-meter-band frequency stand-in, where the old default
  // would resolve to a real "20m" tab for an operator no one has
  // identified — `currentFreq` keeps its `number` contract (no fourth
  // production file touched to widen it), but `NaN` cannot satisfy
  // `freq >= band.start && freq <= band.end` for any real band.
  return {
    currentFreq: state ? activeRx(state).freqHz ?? Number.NaN : Number.NaN,
  };
}

/* ── Antenna ────────────────────────────────────────────────── */

export interface AntennaProps {
  /** Selected TX port, or `null` while unobserved — never the fabricated
   *  port 1 the old `?? 1` lit (MOR-2978). */
  txAntenna: number | null;
  /** RX-antenna override on the observed port, or `null` while either the
   *  port or the override is unobserved (MOR-2978 — the same "never derive
   *  from a half-observed pair" rule `deriveAntenna` applies). */
  rxAnt: boolean | null;
  antennaCount: number;
  hasRxAntenna: boolean;
}

export function toAntennaProps(
  state: ServerState | null,
  caps: Capabilities | null,
): AntennaProps {
  // MOR-2978: an unobserved port never silently resolves to port 1's
  // reading, and `rxAnt` needs the port AND the port's override field
  // honestly observed — `deriveAntenna`'s doctrine, in this file's idiom.
  const txAntennaRaw = state?.txAntenna;
  const txAntennaKnown = topFieldAvailable(state, 'txAntenna')
    && txAntennaRaw !== undefined && txAntennaRaw !== null;
  const txAntenna = txAntennaKnown ? txAntennaRaw : null;
  const rxAntennaField = txAntennaRaw === 2 ? 'rxAntenna2' : 'rxAntenna1';
  const rxAntennaRaw = txAntennaRaw === 2 ? state?.rxAntenna2 : state?.rxAntenna1;
  const rxAnt = txAntennaKnown && topFieldAvailable(state, rxAntennaField)
    && typeof rxAntennaRaw === 'boolean'
    ? rxAntennaRaw : null;

  return {
    txAntenna,
    rxAnt,
    // MOR-1409 A11: no fabricated single-antenna default — `antennaCount`
    // drives a button-generation loop in the (unowned-by-A11) antenna
    // panel, so `0` (never render an antenna button) is the honest "we
    // don't know how many antenna ports this radio has" value, exactly as
    // an empty capability-derived choice set is for `toAgcProps`/
    // `toFilterProps`.
    antennaCount: caps?.antennas ?? 0,
    hasRxAntenna: hasCap(caps, 'rx_antenna'),
  };
}

/* ── Scan Panel ──────────────────────────────────────────────── */

export interface ScanProps {
  // `scanning` keeps its `boolean` (not `boolean | null`) contract — see
  // `toRitXitProps`' header comment: `ScanPanel.svelte`'s `HardwareButton
  // active={…}` prop is typed `boolean | undefined`, so widening breaks a
  // non-A12-owned consumer's compile. `false` is the conservative "not
  // scanning" reading. `scanType`/`scanResumeMode` still fix to `NaN` —
  // pure comparison consumers (button `active` matching against a fixed
  // value list), golden-safe (plan §5).
  scanning: boolean;
  scanType: number;
  scanResumeMode: number;
  /** Whether `scanning` is honestly observed — the STOP key exposes the
   *  confirmed state and stays disabled until observed (MOR-2979). */
  scanningKnown: boolean;
}

export function toScanProps(state: ServerState | null): ScanProps {
  return {
    scanning: state?.scanning ?? false,
    scanType: state?.scanType ?? Number.NaN,
    scanResumeMode:
      state?.scanResumeMode === undefined || state?.scanResumeMode === null
        ? Number.NaN
        : state.scanResumeMode & 0x0f,
    // MOR-2979: STOP has no visibility gate (always rendered), so the props
    // must carry knownness — available AND present, never the collapsed
    // `?? false`.
    scanningKnown: topFieldAvailable(state, 'scanning') && typeof state?.scanning === 'boolean',
  };
}

/* ── Audio Spectrum Panel ────────────────────────────────────── */

export interface AudioSpectrumProps {
  filterWidth: number;
  manualNotch: boolean;
  notchFreq: number;
  /** The manual-notch control's published display domain, present only
   *  when the radio declares a usable one — same source selection as
   *  `DspProps.notchFreqDomain` (one shared helper). Absent, not null,
   *  when the radio publishes nothing usable. */
  notchFreqDomain?: ControlDisplayDomain;
  contour: number;
  contourFreq: number;
}

export function toAudioSpectrumProps(
  state: ServerState | null,
  caps: Capabilities | null,
): AudioSpectrumProps {
  const rx = state ? activeRx(state) : null;
  const { notchFreq, notchFreqDomain } = manualNotchReading(state, caps);

  return {
    // MOR-1409 A12: twin of `toFilterProps.filterWidth` above — same fix,
    // same rationale, guarded at the same FilterPanel.svelte consumer
    // boundary. The `AudioSpectrumPanel`/`AudioSpectrumCanvas` consumer
    // path is a numeric/animation consumer (comparison-safe), not
    // string-formatted.
    filterWidth: rx?.filterWidth ?? Number.NaN,
    manualNotch: rx?.manualNotch ?? false,
    // notchFilter (MOR-1548): reclassified receiver-scoped.
    notchFreq,
    ...(notchFreqDomain !== null ? { notchFreqDomain } : {}),
    contour: rx?.contour ?? 0,
    // contourFreq is not yet exposed in ServerState; default to centre.
    contourFreq: 128,
  };
}

/* ── Memory Panel ────────────────────────────────────────────── */

export interface MemoryPanelProps {
  /** Active receiver frequency (Hz) — used by "store VFO → channel". */
  activeFreqHz: number;
  /** Active receiver mode — used by "store VFO → channel". */
  activeMode: string;
  /** False only during a relative Selected/Unselected bootstrap epoch. */
  vfoIdentityKnown: boolean;
}

export function toMemoryPanelProps(
  state: ServerState | null,
  caps: Capabilities | null = null,
): MemoryPanelProps {
  const rx = state ? activeRx(state) : null;
  const receiverKey = state?.active === 'SUB' ? 'sub' : 'main';
  // MOR-1409 A12: no fabricated 0 Hz / empty-string stand-ins for an
  // unobserved active receiver. Same `NaN`/`''` non-fabricating-sentinel
  // convention `toVfoProps`/`toFilterProps` already use for the same
  // field shapes — `MemoryPanel.svelte`'s "store VFO → channel" action only
  // reads these on an explicit user click, never during initial render.
  return {
    activeFreqHz: rx?.freqHz ?? Number.NaN,
    activeMode: rx?.mode ?? '',
    vfoIdentityKnown: !relativeVfoIdentityUnknown(state, caps, receiverKey),
  };
}

/* ── Amber Telemetry Strip ───────────────────────────────────── */

export interface AmberTelemetryProps {
  vdRaw: number | null;
  idRaw: number | null;
}

export function toAmberTelemetryProps(state: ServerState | null): AmberTelemetryProps {
  // No temp field: the IC-7610 exposes no temperature over CI-V and
  // `ServerState` carries none, so the dead TEMP tile was dropped (MOR-483).
  return {
    vdRaw: state?.vdMeter ?? null,
    idRaw: state?.idMeter ?? null,
  };
}

/* ── VFO Control Panel ───────────────────────────────────────── */

export interface VfoControlProps {
  mode: string;
  isCwMode: boolean;
  /** MOR-2729: an unread break-in stays null — the BK key derives no
   *  fabricated "current" value to cycle from. */
  breakInMode: number | null;
  /** MOR-2729: the profile-declared break-in cycle domain — `[]` means no
   *  break-in key at all (X6100, X6200). */
  breakInChoices: readonly BreakInChoice[];
  hasDualRx: boolean;
  hasSplit: boolean;
  hasRit: boolean;
  hasTuner: boolean;
  hasCw: boolean;
  hasBreakIn: boolean;
}

export function toVfoControlProps(
  state: ServerState | null,
  caps: Capabilities | null,
): VfoControlProps {
  const rx = state ? activeRx(state) : null;
  // MOR-2673: `''` is the unread sentinel — it never equals 'CW'/'CW-R',
  // so an unobserved mode can never light the CW-only controls.
  const mode = rx?.mode ?? '';
  return {
    mode,
    isCwMode: mode === 'CW' || mode === 'CW-R',
    breakInMode: state?.breakIn ?? null,
    hasDualRx: hasCap(caps, 'dual_rx'),
    hasSplit: hasCap(caps, 'split'),
    hasRit: hasCap(caps, 'rit'),
    hasTuner: hasCap(caps, 'tuner'),
    hasCw: hasCap(caps, 'cw'),
    hasBreakIn: hasCap(caps, 'break_in'),
    // MOR-2729: same absent === empty rule as the CW panel.
    breakInChoices: caps?.breakInChoices ?? [],
  };
}

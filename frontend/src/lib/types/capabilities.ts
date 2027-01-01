// Capabilities — mirrors backend /api/v1/capabilities schema
import {
  compareExactDecimals, exactDecimalInteger, exactDecimalNumber, exactDecimalOnLattice,
  exactDecimalString, type ExactDecimal,
} from './exact-decimal';

export interface Band {
  name: string;
  start: number;
  end: number;
  default: number;
  bsrCode?: number;
}

export interface FreqRange {
  start: number;
  end: number;
  label: string;
  bands?: Band[];
  /** True when this range is a VHF/UHF repeater band (2 m / 70 cm). Absent
   *  means false. Drives the per-receiver repeater-strip gate (MOR-2111);
   *  the band identity always comes from profile data, never from a
   *  frequency written here. */
  repeater?: boolean;
}

export interface ScopeConfig {
  centerMode: boolean;
  amplitudeMax: number;
  defaultSpan: number;
}

/** MOR-5509 S1 (design 3.3): how a source delivers a view — `fixed`: one native line the hub projects; `view`: it renders each demanded view. */
export type ScopeResolution = 'fixed' | 'view';

/**
 * MOR-5509 S1 (design 3.7): one panorama source's published facts, keyed by
 * source id (`radio`, `audio_fft`, `iq_fft`). The panorama's zoom limits and
 * requested frame rate read this, not the radio's profile.
 */
export interface ScopeSourceCap {
  /** Absent on a server that predates it. A newer server may send a value this client does not know; it is kept, never rejected. */
  resolution?: ScopeResolution;
  /** Full view widths in Hz the source steps through — the radio's presets; empty for a source without presets. */
  spanChoicesHz: readonly number[];
  /** Narrowest follow span the source renders in Hz; null when `spanChoicesHz` governs or it states none. */
  minSpanHz: number | null;
  /** Widest follow span the source renders in Hz; null when `spanChoicesHz` governs or it states none. */
  maxSpanHz: number | null;
  /** Highest frame rate the source delivers, in frames per second. */
  maxFps: number;
}

export interface AudioConfig {
  sampleRate: number;
  channels: number;
  codecs: string[];
  jitterFloorMs?: number;
  jitterCeilingMs?: number;
}

export interface FilterSegmentConfig {
  hzMin: number;
  hzMax: number;
  stepHz: number;
  indexMin: number;
}

export interface FilterModeConfig {
  defaults: number[];
  fixed: boolean;
  /** Quantisation of the filter WIDTH for this mode. */
  stepHz?: number;
  /** Passband-tuning step for this mode, in Hz. Absent means the mode has no
   *  twin PBT at all -- the IC-7300 Advanced Manual heads its Twin PBT section
   *  "SSB, CW, RTTY and AM modes" -- so a consumer must read its absence as
   *  "no PBT here", never as a default. Every shipped profile that declares the
   *  `pbt` capability declares this for every mode in its filter table other
   *  than FM, WFM and DV, and for none of those three -- enforced on the
   *  server side by
   *  `test_pbt_step_declared_by_every_shipped_pbt_capable_profile`. So within
   *  that table an absent value cannot mean "this radio was not migrated yet",
   *  nor "this mode was not filled in". A mode with no entry of its own is
   *  outside the guarantee, but not necessarily without a step:
   *  `resolveFilterModeConfig` falls back to a related entry -- `CW-R` to
   *  `CW`, `RTTY-R` to `RTTY`, the SSB variants to `SSB` -- and then carries
   *  that mode's value. Only a mode with neither an entry nor a fallback, as
   *  the IC-7610's `PSK` is, resolves to no config at all, and nothing here
   *  speaks for whether that radio has twin PBT there.
   *  Distinct from `stepHz` above, which quantises the filter WIDTH; the two
   *  are both 200 in AM and differ in USB. */
  pbtStepHz?: number;
  minHz?: number;
  maxHz?: number;
  segments?: FilterSegmentConfig[];
  table?: number[];
  /** Narrow-state variant of `table` (MOR-4434): the widths the radio's
   *  SH codes map to while NARROW is on, in the profile's own order.
   *  Present only when the profile declares `narrow_table` for the mode
   *  (the server omits it otherwise); absent means the mapping does not
   *  depend on the narrow state. Consumers must not read it directly —
   *  `resolveFilterModeConfig` selects the active table for the observed
   *  narrow state and publishes it as `table`. */
  narrowTable?: number[];
}

export interface KeyboardBindingConfig {
  id: string;
  action: string;
  sequence: string[];
  section: string;
  label?: string;
  description?: string;
  modifiers?: string[];
  repeatable?: boolean;
  params?: Record<string, unknown>;
}

export interface KeyboardConfig {
  leaderKey: string;
  leaderTimeoutMs: number;
  altHints: boolean;
  helpTitle: string;
  bindings: KeyboardBindingConfig[];
}

export interface ControlRange {
  range_min?: number;
  range_max?: number;
  raw_min: number;
  raw_max: number;
  raw_center?: number;
  display_min?: number;
  display_max?: number;
  display_unit?: string;
  decode_quantum?: number;
  encode_rounding?: string;
  /** Whole-watt CI-V power write lattice (MOR-4352), backend-validated;
   *  pass-through data for the client, published beside the raw band. */
  write_quantum_w?: number;
  style?: string;
}

export type ControlQuantization =
  | 'nearest_ties_down'
  | 'nearest_ties_up'
  | 'floor'
  | 'ceil'
  | 'reject';
export type ControlRestoration = 'exact' | 'unavailable';

export interface ControlLookupPoint {
  readonly raw: number;
  readonly display: ExactDecimal;
}

interface ControlDomainBase {
  readonly range_min?: number;
  readonly range_max?: number;
  readonly raw_min: number;
  readonly raw_max: number;
  readonly raw_step: number;
  readonly raw_origin: number;
  readonly display_min: ExactDecimal;
  readonly display_max: ExactDecimal;
  readonly display_step: ExactDecimal;
  readonly display_origin: ExactDecimal;
  readonly display_unit: string;
  readonly style?: string;
  readonly quantization: ControlQuantization;
  readonly restoration: ControlRestoration;
}

export interface ScalarControlDomain extends ControlDomainBase {
  readonly mapping: 'identity' | 'linear';
  readonly raw_center?: never;
  readonly display_center?: never;
  readonly lookup?: never;
}

export interface CenteredControlDomain extends ControlDomainBase {
  readonly mapping: 'centered';
  readonly raw_center: number;
  readonly display_center: ExactDecimal;
  readonly lookup?: never;
}

export interface LookupControlDomain extends ControlDomainBase {
  readonly mapping: 'lookup';
  readonly raw_center?: never;
  readonly display_center?: never;
  readonly lookup: readonly ControlLookupPoint[];
}

export type ControlDomain = ScalarControlDomain | CenteredControlDomain | LookupControlDomain;

/** Sides `vfo_equalize` can overwrite (MOR-6159); Core: `VfoEqualizeDirection`. */
export const VFO_EQUALIZE_DIRECTIONS = ['selected_to_other', 'a_to_b', 'main_to_sub'] as const;
export type VfoEqualizeDirection = (typeof VFO_EQUALIZE_DIRECTIONS)[number];

export type VfoScheme = 'single' | 'ab' | 'ab_shared' | 'main_sub';
export type VfoReadback = 'absolute' | 'selected_unselected' | 'none';

/** Whether send_cw_text works on this radio (MOR-3678), from the profile's
 *  `[cw_text]`. Separate from the `cw` tag, which drives the decoder and
 *  keyer controls. The server enforces `maxLength`; clients only display. */
export interface CwTextCapability {
  supported: boolean;
  maxLength: number;
  /** Keyer memory channel the text is written to; null when the radio
   *  sends text directly. */
  memoryChannel: number | null;
}

export type MemoryAddressing = 'channel' | 'group_channel' | 'band_channel';

/** The profile's `[memory]` section (MOR-5860): how the radio's stored
 *  memory channels are addressed. `channel` is one numbered list; the
 *  other two name a channel by a group or band code and a number. The
 *  bounds are inclusive. `recall` says `set_memory_mode` with
 *  `{ channel, group }` (`group` within `firstGroup`..`lastGroup`, the
 *  first group on a `channel` list) recalls that channel; `{ channel }`
 *  alone is the older form and is not a recall on every radio. */
export interface MemoryCapability {
  addressing: MemoryAddressing;
  firstGroup: number;
  lastGroup: number;
  firstChannel: number;
  lastChannel: number;
  recall: boolean;
}

export interface WebRtcCapabilities {
  available: boolean;
  enabled: boolean;
}

export interface TxBand {
  name: string;
  start: number;
  end: number;
  /** Rated maximum TX power of this band in watts (MOR-3634), from the
   *  profile's band row. Absent when the band declares none; the flat
   *  `Capabilities.maxPowerW` applies. Scales the RF power slider only. */
  maxPowerW?: number;
}

export interface DataModeInput {
  value: number;
  label: string;
}

/** One profile-declared Manual Notch Width choice (MOR-1685): a raw wire
 *  value with its display label, in the profile's own value order. */
export interface NotchWidthChoice {
  value: number;
  label: string;
}

/** One profile-declared break-in choice (MOR-2729): a raw wire value with
 *  its display label, in the profile's own value order. */
export interface BreakInChoice {
  value: number;
  label: string;
}

/** One band group of a preamp command whose first digit is the band
 *  (MOR-6247). */
export interface PreampBandGroup {
  /** The digit the radio's preamp command carries for this group. */
  group: number;
  /** The tuning range the group serves, as `[minHz, maxHz)`. */
  minHz: number;
  maxHz: number;
  /** The steps this group accepts, out of the radio-wide `preValues`. */
  values: number[];
  /** Labels by `String(step)`; `{}` when the profile declares none. */
  labels: Record<string, string>;
}

export interface Capabilities {
  [extension: string]: unknown;
  model: string;
  scope: boolean;
  audio: boolean;
  tx: boolean;
  audioTx?: boolean;
  audioTxRoute?: 'lan' | 'usb' | 'acc' | null;
  audioTxRequiredModInputSource?: number | null;
  capabilities: string[];
  /** Notes on two loader-derived tags in `capabilities` (MOR-2535,
   *  MOR-5172), never hand-listed in a profile `features` array:
   *  - `filter_width_radio_default`: present exactly when the profile
   *    declares a writeable radio-default width code; gates
   *    `reset_filter_width`.
   *  - `filter_width_readback`: present exactly when the profile declares
   *    `get_filter_width` AND a `[filters.width]` table — a width READING
   *    can arrive, including radios whose width is read-only (G7250,
   *    X6200). Every READ-side width surface (passband overlay, spectrum
   *    authority, width row) gates on this tag; the WRITE side
   *    (`set_filter_width`, the width slider) stays on `filter_width`. */
  /** Whether the profile binds a CI-V power-on command (`power_on` in
   *  rigs/*.toml, MOR-2841) — gates the power-off overlay's Power ON
   *  action. `power_control` alone does not imply it: X6100/X6200 declare
   *  the capability for the RF-power level only. Absent on older servers
   *  (treated as unknown, not false). */
  powerOnCommand?: boolean;
  /** Present only when the radio's profile forbids transmit (a
   *  `[receive_only]` table): the page offers no band/mode/filter
   *  choice and sends no tuning command. Absent on every other
   *  radio — treat absence as false, never as unknown. */
  receiveOnly?: boolean;
  /** Absent on older servers. */
  cwText?: CwTextCapability;
  /** The profile's `[memory]` section. Present only when the active
   *  profile declares it (and on newer servers); absent means memory
   *  channels cannot be stepped from here — never a client-side range. */
  memory?: MemoryCapability;
  receivers: number;
  vfoScheme: VfoScheme;
  /** Provider identity semantics; absent on older compatible servers. */
  vfoReadback?: VfoReadback;
  /** Which side `vfo_equalize` overwrites (MOR-6159). Absent when the radio
   *  has no such copy and on older servers; an unknown value means the
   *  direction is not known. Only the hover text reads it. */
  vfoEqualizeDirection?: string;
  /** MOR-4565: `true` only when the active profile declares
   *  `[vfo].front_panel_vfo_change_by_transport` `"unreported"` for the live
   *  link (the Xiegu G7250 over LAN): a VFO change made on the radio's own
   *  front panel does not reach Core over that link, so the served VFO
   *  readings can be those of a VFO the radio has since left. Absent when
   *  the profile claims nothing for the link, which does not mean the radio
   *  reports it. Absent on older servers. */
  frontPanelVfoChangeUnreported?: boolean;
  freqRanges: FreqRange[];
  /** Resolved CTCSS chart in centiHz, in the profile table's own order.
   *  Present only when the profile declares `[ctcss]` (MOR-2111). */
  ctcssTones?: number[];
  modes: string[];
  /** Profile-declared mode families (MOR-3679, `[modes] families`):
   *  family name -> mode names from `modes`, e.g. `{ cw: ['CW-U', 'CW-L'] }`.
   *  `{}` when the profile declares none; absent on older servers. Read the
   *  radio's CW modes from here instead of a client-side list. */
  modeFamilies?: Record<string, string[]>;
  filters: string[];
  filterWidthMin?: number;   // Min filter width in Hz (default 50)
  filterWidthMax?: number;   // Max filter width in Hz (default 9999)
  filterConfig?: Record<string, FilterModeConfig>;
  attValues?: number[];   // Attenuator dB steps (e.g. [0,20] for IC-7300; IC-7610 is 16 x 3 dB steps per rigs/ic7610.toml)
  attLabels?: Record<string, string>;  // Attenuator labels (e.g. {"0":"OFF","6":"6dB"})
  preValues?: number[];   // Preamp levels: 0 = off, 1 = P1, 2 = P2, etc.
  preLabels?: Record<string, string>;  // Preamp labels (e.g. {"0":"OFF","1":"P1","2":"P2"})
  /** One band group of a preamp command whose first digit is the band
   *  (MOR-6247, `[[preamp.band_groups]]`). `[minHz, maxHz)` is the tuning
   *  range the group serves; `values`/`labels` are the steps it accepts.
   *  The entry holding the receiver's tuned frequency names the offered
   *  steps (see `lib/radio/preamp-band-groups.ts`); `preValues`/`preLabels`
   *  stay the radio-wide domain. `[]` on every other radio. */
  preBandGroups?: PreampBandGroup[];
  agcModes?: number[];    // AGC mode values (e.g. [1,2,3] = FAST/MID/SLOW)
  agcLabels?: Record<string, string>;  // AGC mode labels (e.g. {"1":"FAST","2":"MID","3":"SLOW"})
  /** MOR-6252: the AGC mode in which this radio's S-meter can stop moving;
   *  absent when the profile declares none. */
  agcSMeterStopsMode?: number;
  scanTypeValues?: number[];    // Profile-declared scan start types
  scanTypeLabels?: Record<string, string>;
  scanResumeValues?: number[];  // Profile-declared scan resume modes
  scanResumeLabels?: Record<string, string>;
  /** Profile-declared Manual Notch Width choices (MOR-1685), in value
   *  order — present with the profile's choices, `[]` when the radio
   *  declares none, absent on older servers (scalar fallback). */
  notchWidthChoices?: NotchWidthChoice[];
  /** Profile-declared break-in choices (MOR-2729), in value order — `[]`
   *  when the radio declares none (X6100, X6200: no break-in control at
   *  all); an absent field means the same `[]` (no break-in control). */
  breakInChoices?: BreakInChoice[];
  /** RF/SQL control model (MOR-1447 leg 2): "separate" (default, two
   *  independent controls) or "combined" (Icom-style single RF/SQL knob).
   *  Absent on older servers — treat as "separate". */
  rfSqlControlModel?: 'separate' | 'combined';
  dataModeCount?: number;
  dataModeLabels?: Record<string, string>;
  dataModeInputs?: DataModeInput[];
  /** MOR-4822: this link carries the computer's voice only with DATA on. The
   *  station switches it itself; the page keys once its TX sound has started.
   *  Absent on every other radio and on older servers. */
  computerVoiceNeedsData?: boolean;
  keyboard?: KeyboardConfig | null;
  antennas?: number;      // Number of antenna ports
  hasRxAntenna?: boolean;
  /** MOR-7056: the radio is reached through a station on another computer; the
   *  value is opaque and tells one station from another. Not from the backend:
   *  the host that serves this page says it with the
   *  `X-RigPlane-Remote-Station` header of this very answer. */
  remoteStation?: string;
  /** Full view widths in Hz (end - start), NOT radio presets: on CENTER a
   *  half-width (Icom CI-V) preset appears as twice its number
   *  (server: `profile.scope_span_view_widths_hz`, since #4565). The native
   *  width reader returns `span_choices_hz[i]` unchanged — no client ×2. */
  span_choices_hz?: readonly number[];
  scopeSources?: readonly string[];
  scopeDefaultSourceId?: 'radio' | 'audio_fft' | 'iq_fft' | null;
  scopeSource?: string | null;  // "hardware", "audio_fft", or null
  audioFftAvailable?: boolean;  // true when audio FFT scope is available (even with hardware scope)
  /** MOR-5509 S1: scope subscription features this server understands (`"ext"`, …). Absent on older servers; the client asks only for those it uses. Unknown strings are kept. */
  scopeFeatures?: readonly string[];
  /** MOR-5509 S1: each scope source's own facts by source id (`ScopeSourceCap`). Absent on older servers, which publish only the radio's `span_choices_hz`. */
  scopeSourceCaps?: Readonly<Record<string, ScopeSourceCap>>;
  scopeConfig?: ScopeConfig;
  /** Scope REF adjustable range (MOR-3694), from the profile's `[scope]`
   *  section, published under the profile fields' own names. Present only
   *  when the profile declares all three; absent means the REF steppers
   *  fail closed — never a client-side fallback range. `ref_step_db` is
   *  the radio's resolution (0.5 dB on the Icom rigs), NOT the button
   *  grid (a UI constant). */
  ref_min_db?: number;
  ref_max_db?: number;
  ref_step_db?: number;
  audioConfig: AudioConfig;
  webrtc: WebRtcCapabilities;
  controls?: Readonly<Record<string, ControlRange | ControlDomain>>;
  txBands: TxBand[] | null;
  /** The profile's flat rated maximum TX power in watts (MOR-3634), the base
   *  `TxBand.maxPowerW` is compared with. Absent when the profile declares
   *  none, and on older servers. */
  maxPowerW?: number;
  /** How the radio's power level is scaled (MOR-3634), the attached radio's
   *  own `native_power_unit`: `raw_255` (Icom) is a percentage of the CURRENT
   *  band's rated maximum, `watts` (Yaesu CAT) a fraction of the flat
   *  `maxPowerW`. Absent when the radio does not declare it. */
  powerUnit?: 'raw_255' | 'watts';
  /** MOR-5865: the profile's documented factory RTTY tones (`[rtty]` in the
   *  rig profile, the manual's default). The Audio Scope's mark/space markers
   *  and the centre of its RTTY passband follow them. Absent when the radio
   *  declares none and on older servers: no RTTY marker is drawn then. */
  rttyTones?: Readonly<{ markHz: number; shiftHz: number; dial: 'mark' | 'centre' }>;
  meterCalibrations?: Record<string, MeterCalPoint[]>;
  meterRedlines?: Record<string, number>;
}

export interface MeterCalPoint {
  raw: number;
  actual: number;
  label: string;
}

function invalid(path: string, expected: string): never {
  throw new TypeError(`Invalid capabilities payload at ${path}: expected ${expected}`);
}

function requireRecord(value: unknown, path: string): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    invalid(path, 'an object');
  }
  return value as Record<string, unknown>;
}

function requireString(value: unknown, path: string): void {
  if (typeof value !== 'string') invalid(path, 'a string');
}

function requireBoolean(value: unknown, path: string): void {
  if (typeof value !== 'boolean') invalid(path, 'a boolean');
}

function requireStringArray(value: unknown, path: string): void {
  if (!Array.isArray(value)) invalid(path, 'an array');
  value.forEach((item, index) => requireString(item, `${path}[${index}]`));
}

function requireInteger(value: unknown, path: string, positive = false): void {
  if (
    typeof value !== 'number'
    || !Number.isInteger(value)
    || !Number.isFinite(value)
    || (positive && value <= 0)
  ) {
    invalid(path, positive ? 'a positive integer' : 'an integer');
  }
}

function requireFiniteNumber(value: unknown, path: string): void {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    invalid(path, 'a finite number');
  }
}

const DOMAIN_REQUIRED_KEYS = [
  'raw_min', 'raw_max', 'raw_step', 'raw_origin',
  'display_min', 'display_max', 'display_step', 'display_origin', 'display_unit',
  'mapping', 'quantization', 'restoration',
] as const;
const DOMAIN_KEYS = new Set([
  ...DOMAIN_REQUIRED_KEYS, 'style', 'range_min', 'range_max',
  'raw_center', 'display_center', 'decode_quantum', 'encode_rounding', 'lookup',
  'write_quantum_w',
]);
const EXPLICIT_DOMAIN_KEYS = new Set([
  'raw_step', 'raw_origin', 'display_step', 'display_origin', 'display_center',
  'mapping', 'quantization', 'restoration', 'lookup',
]);

function finiteNumber(value: unknown, path: string): number {
  requireFiniteNumber(value, path);
  return value as number;
}

function safeInteger(value: unknown, path: string): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value)) {
    invalid(path, 'a safe integer');
  }
  return value;
}

function choice<T extends string>(value: unknown, path: string, values: readonly T[]): T {
  if (typeof value !== 'string' || !values.includes(value as T)) {
    invalid(path, values.join(' | '));
  }
  return value as T;
}

function validateRawAxis(
  low: number,
  high: number,
  step: number,
  origin: number,
  path: string,
): void {
  if (low >= high) invalid(path, 'min < max');
  if (step <= 0) invalid(`${path}_step`, '> 0');
  if (origin < low || origin > high) invalid(`${path}_origin`, 'inside its declared range');
  if (!exactDecimalOnLattice(exactDecimalInteger(low), exactDecimalInteger(origin), exactDecimalInteger(step))) invalid(`${path}_min`, 'a value on its declared lattice');
  if (!exactDecimalOnLattice(exactDecimalInteger(high), exactDecimalInteger(origin), exactDecimalInteger(step))) invalid(`${path}_max`, 'a value on its declared lattice');
}

function validateDisplayAxis(
  low: ExactDecimal, high: ExactDecimal, step: ExactDecimal, origin: ExactDecimal, path: string,
): void {
  if (compareExactDecimals(low, high) >= 0) invalid(path, 'min < max');
  if (compareExactDecimals(step, exactDecimalInteger(0)) <= 0) invalid(`${path}_step`, '> 0');
  if (compareExactDecimals(origin, low) < 0 || compareExactDecimals(origin, high) > 0) invalid(`${path}_origin`, 'inside its declared range');
  if (!exactDecimalOnLattice(low, origin, step)) invalid(`${path}_min`, 'a value on its declared lattice');
  if (!exactDecimalOnLattice(high, origin, step)) invalid(`${path}_max`, 'a value on its declared lattice');
}

function validateLookup(
  value: unknown,
  path: string,
  rawAxis: readonly [number, number, number, number],
  displayAxis: readonly [ExactDecimal, ExactDecimal, ExactDecimal, ExactDecimal],
  restoration: ControlRestoration,
  kind: DisplayKind,
): readonly ControlLookupPoint[] {
  if (!Array.isArray(value) || value.length === 0) invalid(path, 'a non-empty array');
  const points = value.map((item, index) => {
    const pointPath = `${path}[${index}]`;
    const point = requireRecord(item, pointPath);
    if (Object.keys(point).length !== 2 || !('raw' in point) || !('display' in point)) {
      invalid(pointPath, 'an object containing exactly raw and display');
    }
    const raw = safeInteger(point.raw, `${pointPath}.raw`);
    const display = readDisplay(point.display, `${pointPath}.display`, kind);
    if (raw < rawAxis[0] || raw > rawAxis[1]) invalid(`${pointPath}.raw`, 'inside its declared range');
    if (!exactDecimalOnLattice(exactDecimalInteger(raw), exactDecimalInteger(rawAxis[3]), exactDecimalInteger(rawAxis[2]))) invalid(`${pointPath}.raw`, 'a value on its declared lattice');
    if (compareExactDecimals(display, displayAxis[0]) < 0 || compareExactDecimals(display, displayAxis[1]) > 0) {
      invalid(`${pointPath}.display`, 'inside its declared range');
    }
    if (!exactDecimalOnLattice(display, displayAxis[3], displayAxis[2])) {
      invalid(`${pointPath}.display`, 'a value on its declared lattice');
    }
    return Object.freeze({ raw, display });
  });
  for (const field of ['raw', 'display'] as const) {
    const values = points.map((point) => point[field]);
    const order = (left: number | ExactDecimal, right: number | ExactDecimal) => field === 'raw'
      ? left as number - (right as number) : compareExactDecimals(left as ExactDecimal, right as ExactDecimal);
    if (values.some((item, index) => index > 0 && order(values[index - 1]!, item) === 0)) invalid(path, `unique ${field} values`);
    const increasing = values.every((item, index) => index === 0 || order(values[index - 1]!, item) < 0);
    const decreasing = values.every((item, index) => index === 0 || order(values[index - 1]!, item) > 0);
    if (values.length > 1 && !increasing && !decreasing) invalid(path, `strictly monotonic ${field} values`);
  }
  const expected = (BigInt(rawAxis[1]) - BigInt(rawAxis[0])) / BigInt(rawAxis[2]) + 1n;
  if (restoration === 'exact' && BigInt(points.length) !== expected) {
    invalid(path, 'complete raw lattice coverage for exact restoration');
  }
  return Object.freeze(points);
}

type DisplayKind = 'number' | 'string';

function readDisplay(value: unknown, path: string, kind: DisplayKind): ExactDecimal {
  if (kind === 'number') {
    if (typeof value !== 'number' || !Number.isFinite(value)) invalid(path, 'a finite number');
    return exactDecimalNumber(value);
  }
  const decimal = exactDecimalString(value);
  if (!decimal) invalid(path, 'a canonical fixed-point decimal string');
  return decimal;
}

function displayKind(raw: Record<string, unknown>, mapping: string, path: string): DisplayKind {
  const values: unknown[] = [raw.display_min, raw.display_max, raw.display_step, raw.display_origin];
  if (mapping === 'centered') values.push(raw.display_center);
  if (mapping === 'lookup' && Array.isArray(raw.lookup)) {
    raw.lookup.forEach((point) => { if (point && typeof point === 'object' && !Array.isArray(point)) values.push((point as Record<string, unknown>).display); });
  }
  const kinds = new Set(values.map((value) => typeof value));
  if (kinds.size !== 1 || (!kinds.has('number') && !kinds.has('string'))) invalid(path, 'a homogeneous all-number or all-canonical-string display domain');
  return kinds.has('number') ? 'number' : 'string';
}

function parseControlDomain(raw: Record<string, unknown>, path: string): ControlDomain {
  const missing = DOMAIN_REQUIRED_KEYS.filter((key) => !(key in raw));
  if (missing.length) invalid(path, `required fields (${missing.join(', ')})`);

  const mapping = choice(raw.mapping, `${path}.mapping`, ['identity', 'linear', 'centered', 'lookup']);
  const quantization = choice(raw.quantization, `${path}.quantization`, [
    'nearest_ties_down', 'nearest_ties_up', 'floor', 'ceil', 'reject',
  ]);
  const restoration = choice(raw.restoration, `${path}.restoration`, ['exact', 'unavailable']);
  const displays = displayKind(raw, mapping, path);
  const rawAxis = [
    safeInteger(raw.raw_min, `${path}.raw_min`), safeInteger(raw.raw_max, `${path}.raw_max`),
    safeInteger(raw.raw_step, `${path}.raw_step`), safeInteger(raw.raw_origin, `${path}.raw_origin`),
  ] as const;
  const displayAxis = [
    readDisplay(raw.display_min, `${path}.display_min`, displays), readDisplay(raw.display_max, `${path}.display_max`, displays),
    readDisplay(raw.display_step, `${path}.display_step`, displays), readDisplay(raw.display_origin, `${path}.display_origin`, displays),
  ] as const;
  if (typeof raw.display_unit !== 'string' || !raw.display_unit.trim()) {
    invalid(`${path}.display_unit`, 'a non-empty string');
  }
  validateRawAxis(...rawAxis, `${path}.raw`);
  validateDisplayAxis(...displayAxis, `${path}.display`);
  if ('range_min' in raw || 'range_max' in raw) {
    if (!('range_min' in raw) || !('range_max' in raw)
      || safeInteger(raw.range_min, `${path}.range_min`) !== rawAxis[0]
      || safeInteger(raw.range_max, `${path}.range_max`) !== rawAxis[1]) {
      invalid(path, 'legacy range equal to explicit raw bounds');
    }
  }
  if (raw.style !== undefined) {
    choice(raw.style, `${path}.style`, ['toggle', 'stepped', 'selector', 'toggle_and_level', 'level_is_toggle']);
  }

  const domain: Record<string, unknown> = { ...raw, ...Object.fromEntries(['min', 'max', 'step', 'origin'].map((field, index) => [`display_${field}`, displayAxis[index]!])), mapping, quantization, restoration };
  if (mapping === 'identity' && rawAxis.some((item, index) => compareExactDecimals(exactDecimalInteger(item), displayAxis[index]!) !== 0)) {
    invalid(path, 'identical raw and display domains for identity mapping');
  }
  if (mapping === 'centered') {
    const rawCenter = safeInteger(raw.raw_center, `${path}.raw_center`);
    const displayCenter = readDisplay(raw.display_center, `${path}.display_center`, displays);
    domain.display_center = displayCenter;
    if (rawCenter < rawAxis[0] || rawCenter > rawAxis[1] || !exactDecimalOnLattice(exactDecimalInteger(rawCenter), exactDecimalInteger(rawAxis[3]), exactDecimalInteger(rawAxis[2]))) {
      invalid(`${path}.raw_center`, 'a value in range on its declared lattice');
    }
    if (compareExactDecimals(displayCenter, displayAxis[0]) < 0 || compareExactDecimals(displayCenter, displayAxis[1]) > 0
      || !exactDecimalOnLattice(displayCenter, displayAxis[3], displayAxis[2])) {
      invalid(`${path}.display_center`, 'a value in range on its declared lattice');
    }
  } else if ('raw_center' in raw || 'display_center' in raw) {
    invalid(path, 'center fields only for centered mapping');
  }
  if (mapping === 'lookup') {
    domain.lookup = validateLookup(raw.lookup, `${path}.lookup`, rawAxis, displayAxis, restoration, displays);
  } else if ('lookup' in raw) {
    invalid(`${path}.lookup`, 'only for lookup mapping');
  }
  return Object.freeze(domain) as unknown as ControlDomain;
}

function normalizeControls(value: unknown): Readonly<Record<string, ControlRange | ControlDomain>> | null {
  const controls = requireRecord(value, '$.controls');
  let changed = false;
  const normalized = Object.fromEntries(Object.entries(controls).map(([name, value]) => {
    const control = requireRecord(value, `$.controls.${name}`);
    const unknown = Object.keys(control).filter((key) => !DOMAIN_KEYS.has(key));
    if (unknown.length) invalid(`$.controls.${name}`, `no unknown keys (${unknown.join(', ')})`);
    const explicit = Object.keys(control).some((key) => EXPLICIT_DOMAIN_KEYS.has(key));
    changed ||= explicit;
    return [name, explicit ? parseControlDomain(control, `$.controls.${name}`) : value];
  }));
  return changed ? Object.freeze(normalized) as Readonly<Record<string, ControlRange | ControlDomain>> : null;
}

function isNotchWidthChoice(value: unknown): value is NotchWidthChoice {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false;
  const entry = value as Record<string, unknown>;
  return typeof entry.value === 'number' && Number.isInteger(entry.value)
    && Number.isSafeInteger(entry.value) && typeof entry.label === 'string';
}

/** MOR-1685: normalise the optional profile-declared notch-width choice
 *  list in place — drop malformed entries (non-integer value or non-string
 *  label), keep the profile's own value order. A present-but-non-array
 *  field throws; a malformed entry is a caps blemish, not a payload
 *  rejection. */
function normalizeNotchWidthChoices(raw: Record<string, unknown>): void {
  if (!Object.prototype.hasOwnProperty.call(raw, 'notchWidthChoices')) return;
  const value = raw.notchWidthChoices;
  if (!Array.isArray(value)) invalid('$.notchWidthChoices', 'an array');
  const choices = value.filter(isNotchWidthChoice)
    .map((entry) => Object.freeze({ value: entry.value, label: entry.label }));
  raw.notchWidthChoices = Object.freeze(choices);
}

function isBreakInChoice(value: unknown): value is BreakInChoice {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false;
  const entry = value as Record<string, unknown>;
  return typeof entry.value === 'number' && Number.isInteger(entry.value)
    && Number.isSafeInteger(entry.value) && typeof entry.label === 'string';
}

/** MOR-2729: same treatment as the notch-width list above — the profile's
 *  own order, malformed entries dropped, frozen in place. */
function normalizeBreakInChoices(raw: Record<string, unknown>): void {
  if (!Object.prototype.hasOwnProperty.call(raw, 'breakInChoices')) return;
  const value = raw.breakInChoices;
  if (!Array.isArray(value)) invalid('$.breakInChoices', 'an array');
  const choices = value.filter(isBreakInChoice)
    .map((entry) => Object.freeze({ value: entry.value, label: entry.label }));
  raw.breakInChoices = Object.freeze(choices);
}

/** MOR-5509 S1: a positive finite span in Hz, or null when the source states no limit. */
function optionalPositiveSpan(value: unknown, path: string): void {
  if (value !== null && (typeof value !== 'number' || !Number.isFinite(value) || value <= 0)) {
    invalid(path, 'a positive number or null');
  }
}

/**
 * MOR-5509 S1 (design 3.7): each scope source's published facts. Keys are
 * source ids. A key this client does not know inside an entry is ignored — a
 * newer server may add a fact; a known key with a wrong type is a payload
 * fault like every other field here.
 */
function validateScopeSourceCaps(value: unknown): void {
  const caps = requireRecord(value, '$.scopeSourceCaps');
  for (const [sourceId, entry] of Object.entries(caps)) {
    const path = `$.scopeSourceCaps.${sourceId}`;
    const cap = requireRecord(entry, path);
    if ('resolution' in cap) requireString(cap.resolution, `${path}.resolution`);
    const choices = cap.spanChoicesHz;
    if (!Array.isArray(choices)) invalid(`${path}.spanChoicesHz`, 'an array');
    choices.forEach((span, index) => {
      if (typeof span !== 'number' || !Number.isFinite(span) || span <= 0
        || (index > 0 && span <= choices[index - 1])) invalid(`${path}.spanChoicesHz`, 'positive increasing widths');
    });
    optionalPositiveSpan(cap.minSpanHz, `${path}.minSpanHz`);
    optionalPositiveSpan(cap.maxSpanHz, `${path}.maxSpanHz`);
    const maxFps = cap.maxFps;
    if (typeof maxFps !== 'number' || !Number.isFinite(maxFps) || maxFps <= 0) invalid(`${path}.maxFps`, 'a positive number');
  }
}

export function validateCapabilities(value: unknown): Capabilities {
  const raw = requireRecord(value, '$');

  requireString(raw.model, '$.model');
  requireBoolean(raw.scope, '$.scope');
  requireBoolean(raw.audio, '$.audio');
  requireBoolean(raw.tx, '$.tx');
  requireStringArray(raw.capabilities, '$.capabilities');
  requireInteger(raw.receivers, '$.receivers', true);
  if (Object.prototype.hasOwnProperty.call(raw, 'hasRxAntenna')) {
    requireBoolean(raw.hasRxAntenna, '$.hasRxAntenna');
  }
  if (Object.prototype.hasOwnProperty.call(raw, 'receiveOnly')) {
    requireBoolean(raw.receiveOnly, '$.receiveOnly');
  }
  for (const field of ['scanTypeValues', 'scanResumeValues'] as const) {
    if (Object.prototype.hasOwnProperty.call(raw, field)) {
      if (!Array.isArray(raw[field])) invalid(`$.${field}`, 'an array');
      raw[field].forEach((entry, index) => requireInteger(entry, `$.${field}[${index}]`));
    }
  }
  if ('preBandGroups' in raw) {
    if (!Array.isArray(raw.preBandGroups)) invalid('$.preBandGroups', 'an array');
    raw.preBandGroups.forEach((value, index) => {
      const path = `$.preBandGroups[${index}]`;
      const row = requireRecord(value, path);
      requireInteger(row.group, `${path}.group`);
      if ((row.group as number) < 0) invalid(`${path}.group`, 'a non-negative integer');
      requireInteger(row.minHz, `${path}.minHz`);
      if ((row.minHz as number) < 0) invalid(`${path}.minHz`, 'a non-negative integer');
      requireInteger(row.maxHz, `${path}.maxHz`, true);
      if ((row.minHz as number) >= (row.maxHz as number)) invalid(path, 'minHz < maxHz');
      if (!Array.isArray(row.values)) invalid(`${path}.values`, 'an array');
      row.values.forEach((entry, i) => requireInteger(entry, `${path}.values[${i}]`));
      const labels = requireRecord(row.labels, `${path}.labels`);
      for (const [key, label] of Object.entries(labels)) requireString(label, `${path}.labels.${key}`);
    });
  }
  if ('span_choices_hz' in raw) {
    const choices = raw.span_choices_hz;
    if (!Array.isArray(choices)) invalid('$.span_choices_hz', 'an array');
    choices.forEach((span, index) => {
      if (typeof span !== 'number' || !Number.isSafeInteger(span) || span <= 0
        || (index > 0 && span <= choices[index - 1])) invalid('$.span_choices_hz', 'positive increasing integer widths');
    });
  }
  // MOR-5509 S1: both keys are additive; unknown feature strings and entry keys are kept.
  if ('scopeFeatures' in raw) requireStringArray(raw.scopeFeatures, '$.scopeFeatures');
  if ('scopeSourceCaps' in raw) validateScopeSourceCaps(raw.scopeSourceCaps);
  normalizeNotchWidthChoices(raw);
  normalizeBreakInChoices(raw);

  // MOR-3694: the scope REF range group is all-or-none, with min < max and
  // a positive step; an absent group is the fail-closed signal.
  const REF_RANGE_FIELDS = ['ref_min_db', 'ref_max_db', 'ref_step_db'] as const;
  const presentRefRangeFields = REF_RANGE_FIELDS.filter((field) =>
    Object.prototype.hasOwnProperty.call(raw, field));
  if (presentRefRangeFields.length !== 0
    && presentRefRangeFields.length !== REF_RANGE_FIELDS.length) {
    invalid('$', 'a complete or absent scope REF range group');
  }
  if (presentRefRangeFields.length === REF_RANGE_FIELDS.length) {
    for (const field of REF_RANGE_FIELDS) {
      requireFiniteNumber(raw[field], `$.${field}`);
    }
    if ((raw.ref_min_db as number) >= (raw.ref_max_db as number)) {
      invalid('$.ref_min_db', 'min < max');
    }
    if ((raw.ref_step_db as number) <= 0) {
      invalid('$.ref_step_db', '> 0');
    }
  }

  const txAudioFields = [
    'audioTx',
    'audioTxRoute',
    'audioTxRequiredModInputSource',
  ] as const;
  const presentTxAudioFields = txAudioFields.filter((field) =>
    Object.prototype.hasOwnProperty.call(raw, field),
  );
  if (presentTxAudioFields.length !== 0 && presentTxAudioFields.length !== txAudioFields.length) {
    invalid('$', 'a complete or absent TX-audio capability group');
  }
  if (presentTxAudioFields.length === txAudioFields.length) {
    requireBoolean(raw.audioTx, '$.audioTx');
    const routes = ['lan', 'usb', 'acc'] as const;
    if (raw.audioTxRoute !== null && !routes.includes(raw.audioTxRoute as typeof routes[number])) {
      invalid('$.audioTxRoute', 'lan | usb | acc | null');
    }
    if (
      raw.audioTxRequiredModInputSource !== null
      && (
        typeof raw.audioTxRequiredModInputSource !== 'number'
        || !Number.isSafeInteger(raw.audioTxRequiredModInputSource)
        || raw.audioTxRequiredModInputSource < 0
      )
    ) {
      invalid('$.audioTxRequiredModInputSource', 'a safe non-negative integer or null');
    }

    const tags = raw.capabilities as string[];
    if (
      raw.audioTx === false
      && (raw.audioTxRoute !== null || raw.audioTxRequiredModInputSource !== null)
    ) {
      invalid('$.audioTx', 'non-contradictory TX-audio capability facts');
    }
    if (
      raw.audioTx === true
      && (
        raw.audioTxRoute === null
        || raw.audio !== true
        || raw.tx !== true
        || !tags.includes('audio')
        || !tags.includes('tx')
        || (
          raw.audioTxRequiredModInputSource !== null
          && (
            raw.audioTxRoute !== 'lan'
            || !tags.includes('mod_input_routing')
          )
        )
      )
    ) {
      invalid('$.audioTx', 'non-contradictory TX-audio capability facts');
    }
  }

  const schemes: readonly VfoScheme[] = ['single', 'ab', 'ab_shared', 'main_sub'];
  if (!schemes.includes(raw.vfoScheme as VfoScheme)) {
    invalid('$.vfoScheme', schemes.join(' | '));
  }
  const expectedReceivers = raw.vfoScheme === 'single' || raw.vfoScheme === 'ab' ? 1 : 2;
  if (raw.receivers !== expectedReceivers) {
    invalid('$.vfoScheme', `${String(raw.vfoScheme)} with receivers=${expectedReceivers}`);
  }
  if (Object.prototype.hasOwnProperty.call(raw, 'vfoReadback')) {
    const readbacks: readonly VfoReadback[] = ['absolute', 'selected_unselected', 'none'];
    if (!readbacks.includes(raw.vfoReadback as VfoReadback)) {
      invalid('$.vfoReadback', readbacks.join(' | '));
    }
  }
  if (Object.prototype.hasOwnProperty.call(raw, 'frontPanelVfoChangeUnreported')) {
    requireBoolean(
      raw.frontPanelVfoChangeUnreported, '$.frontPanelVfoChangeUnreported',
    );
  }

  if (!Array.isArray(raw.freqRanges)) invalid('$.freqRanges', 'an array');
  raw.freqRanges.forEach((value, rangeIndex) => {
    const rangePath = `$.freqRanges[${rangeIndex}]`;
    const range = requireRecord(value, rangePath);
    requireFiniteNumber(range.start, `${rangePath}.start`);
    requireFiniteNumber(range.end, `${rangePath}.end`);
    requireString(range.label, `${rangePath}.label`);
    if ('repeater' in range) {
      requireBoolean(range.repeater, `${rangePath}.repeater`);
    }
    if ('bands' in range) {
      if (!Array.isArray(range.bands)) invalid(`${rangePath}.bands`, 'an array');
      range.bands.forEach((value, bandIndex) => {
        const bandPath = `${rangePath}.bands[${bandIndex}]`;
        const band = requireRecord(value, bandPath);
        requireString(band.name, `${bandPath}.name`);
        requireFiniteNumber(band.start, `${bandPath}.start`);
        requireFiniteNumber(band.end, `${bandPath}.end`);
        requireFiniteNumber(band.default, `${bandPath}.default`);
        if ('bsrCode' in band) {
          requireFiniteNumber(band.bsrCode, `${bandPath}.bsrCode`);
        }
      });
    }
  });
  requireStringArray(raw.modes, '$.modes');
  if ('modeFamilies' in raw) {
    // Same invariants as the Core loader (MOR-3679): each family is a
    // non-empty list of modes from `modes`, a mode in at most one family.
    // Family names are not restricted, so a newer server may add one.
    const families = requireRecord(raw.modeFamilies, '$.modeFamilies');
    const declared = new Set(raw.modes as string[]);
    const seen = new Set<string>();
    for (const [name, members] of Object.entries(families)) {
      const path = `$.modeFamilies.${name}`;
      requireStringArray(members, path);
      if ((members as string[]).length === 0) invalid(path, 'a non-empty array');
      (members as string[]).forEach((mode, index) => {
        if (!declared.has(mode)) invalid(`${path}[${index}]`, 'a mode listed in $.modes');
        if (seen.has(mode)) invalid(`${path}[${index}]`, 'a mode in at most one family');
        seen.add(mode);
      });
    }
  }
  requireStringArray(raw.filters, '$.filters');
  if ('ctcssTones' in raw) {
    if (!Array.isArray(raw.ctcssTones) || raw.ctcssTones.length === 0) {
      invalid('$.ctcssTones', 'a non-empty array');
    }
    raw.ctcssTones.forEach((value, index) => requireInteger(value, `$.ctcssTones[${index}]`));
  }
  if ('dataModeInputs' in raw) {
    if (!Array.isArray(raw.dataModeInputs) || raw.dataModeInputs.length > 6) {
      invalid('$.dataModeInputs', 'an array of at most 6 source options');
    }
    const values = new Set<number>();
    raw.dataModeInputs.forEach((value, index) => {
      const path = `$.dataModeInputs[${index}]`;
      const option = requireRecord(value, path);
      if (Object.keys(option).length !== 2 || !('value' in option) || !('label' in option)) {
        invalid(path, 'exactly value and label');
      }
      requireInteger(option.value, `${path}.value`);
      if ((option.value as number) < 0 || (option.value as number) > 5 || values.has(option.value as number)) {
        invalid(`${path}.value`, 'a unique integer from 0 to 5');
      }
      values.add(option.value as number);
      requireString(option.label, `${path}.label`);
      if (!(option.label as string).trim()) invalid(`${path}.label`, 'a non-empty string');
    });
  }

  if ('computerVoiceNeedsData' in raw) {
    requireBoolean(raw.computerVoiceNeedsData, '$.computerVoiceNeedsData');
  }

  const audioConfig = requireRecord(raw.audioConfig, '$.audioConfig');
  requireInteger(audioConfig.sampleRate, '$.audioConfig.sampleRate', true);
  requireInteger(audioConfig.channels, '$.audioConfig.channels', true);
  requireStringArray(audioConfig.codecs, '$.audioConfig.codecs');

  if (Object.prototype.hasOwnProperty.call(raw, 'cwText')) {
    const cwText = requireRecord(raw.cwText, '$.cwText');
    requireBoolean(cwText.supported, '$.cwText.supported');
    requireInteger(cwText.maxLength, '$.cwText.maxLength', true);
    if (cwText.memoryChannel !== null) {
      requireInteger(cwText.memoryChannel, '$.cwText.memoryChannel', true);
    }
  }

  if (Object.prototype.hasOwnProperty.call(raw, 'memory')) {
    const memory = requireRecord(raw.memory, '$.memory');
    const addressings: readonly MemoryAddressing[] = ['channel', 'group_channel', 'band_channel'];
    if (!addressings.includes(memory.addressing as MemoryAddressing)) {
      invalid('$.memory.addressing', addressings.join(' | '));
    }
    for (const field of ['firstGroup', 'lastGroup', 'firstChannel', 'lastChannel'] as const) {
      requireInteger(memory[field], `$.memory.${field}`);
      if ((memory[field] as number) < 0) invalid(`$.memory.${field}`, 'an integer >= 0');
    }
    if ((memory.firstGroup as number) > (memory.lastGroup as number)) {
      invalid('$.memory.firstGroup', 'firstGroup <= lastGroup');
    }
    if ((memory.firstChannel as number) > (memory.lastChannel as number)) {
      invalid('$.memory.firstChannel', 'firstChannel <= lastChannel');
    }
    requireBoolean(memory.recall, '$.memory.recall');
  }

  const webrtc = requireRecord(raw.webrtc, '$.webrtc');
  requireBoolean(webrtc.available, '$.webrtc.available');
  requireBoolean(webrtc.enabled, '$.webrtc.enabled');

  if (raw.txBands !== null) {
    if (!Array.isArray(raw.txBands)) invalid('$.txBands', 'an array or null');
    raw.txBands.forEach((value, index) => {
      const band = requireRecord(value, `$.txBands[${index}]`);
      requireString(band.name, `$.txBands[${index}].name`);
      requireInteger(band.start, `$.txBands[${index}].start`);
      requireInteger(band.end, `$.txBands[${index}].end`);
      if ('maxPowerW' in band) {
        requireInteger(band.maxPowerW, `$.txBands[${index}].maxPowerW`, true);
      }
    });
  }
  if ('maxPowerW' in raw) requireInteger(raw.maxPowerW, '$.maxPowerW', true);
  if ('powerUnit' in raw && raw.powerUnit !== 'raw_255' && raw.powerUnit !== 'watts') {
    invalid('$.powerUnit', '"raw_255" or "watts"');
  }
  if ('rttyTones' in raw && raw.rttyTones != null) {
    const tones = requireRecord(raw.rttyTones, '$.rttyTones');
    requireInteger(tones.markHz, '$.rttyTones.markHz', true);
    requireInteger(tones.shiftHz, '$.rttyTones.shiftHz', true);
    if (tones.dial !== 'mark' && tones.dial !== 'centre') invalid('$.rttyTones.dial', '"mark" or "centre"');
  }

  if ('controls' in raw) {
    const controls = normalizeControls(raw.controls);
    if (controls) return { ...raw, controls } as unknown as Capabilities;
  }

  return raw as unknown as Capabilities;
}

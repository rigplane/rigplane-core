// Shared tuning step. `TuningStepDriver` (one per page) resolves the step
// from the active receiver's mode and frequency; a manual step is
// remembered per band/mode pair, and AUTO off means one fixed step.

import { localSupervisorAdvertised } from '../local-extensions/manifest';
import { radio } from './radio.svelte';
import { findActiveBroadcastBand } from '../../components-v2/controls/broadcast-presets';

/** Available tuning steps in Hz */
export const TUNING_STEPS = [10, 50, 100, 250, 500, 1_000, 5_000, 9_000, 10_000, 12_500, 25_000, 100_000] as const;

const STORAGE_STEP_KEY = 'rigplane.tuning-step-hz';
const STORAGE_AUTO_KEY = 'rigplane.tuning-step-auto';
const STORAGE_REMEMBERED_KEY = 'rigplane.tuning-step-remembered-v1';

/** Band classes for step resolution. Broadcast wins; the rest split at 30 MHz. */
type TuningBandClass = 'broadcast' | 'hf' | 'vhf-up';

const HF_VHF_BOUNDARY_HZ = 30_000_000;

/** Mode families for step resolution. Data variants resolve to their base mode's family. */
type TuningModeFamily = 'cw' | 'ssb' | 'rtty' | 'am' | 'fm' | 'dv' | 'other';

const MODE_FAMILIES: readonly TuningModeFamily[] = ['cw', 'ssb', 'rtty', 'am', 'fm', 'dv', 'other'];

/** Upper-cased mode name to family (every mode the rig profiles declare; else 'other'). */
const MODE_FAMILY: Record<string, TuningModeFamily> = {
  'CW': 'cw', 'CW-R': 'cw', 'CW-U': 'cw', 'CW-L': 'cw',
  'USB': 'ssb', 'LSB': 'ssb',
  'RTTY': 'rtty', 'RTTY-R': 'rtty', 'RTTY-L': 'rtty', 'RTTY-U': 'rtty',
  'AM': 'am', 'AM-N': 'am',
  'FM': 'fm', 'FM-N': 'fm', 'WFM': 'fm',
  'DV': 'dv', 'C4FM': 'dv', 'C4FM-DN': 'dv', 'C4FM-VW': 'dv',
  'DATA-U': 'ssb', 'DATA-L': 'ssb',
  'DATA-FM': 'fm', 'DATA-FM-N': 'fm',
  'DIG': 'other', 'DIGI': 'other',
  'PSK': 'other', 'PSK-R': 'other',
};

function resolveModeFamily(mode: string): TuningModeFamily {
  return MODE_FAMILY[(mode ?? '').toUpperCase()] ?? 'other';
}

export function resolveBandClass(freqHz: number): TuningBandClass {
  if (findActiveBroadcastBand(freqHz) !== null) {
    return 'broadcast';
  }
  return freqHz >= HF_VHF_BOUNDARY_HZ ? 'vhf-up' : 'hf';
}

interface TuningStepRule {
  band: TuningBandClass;
  family: TuningModeFamily;
  stepHz: number;
}

// Owner-ruled (MOR-7236): CW 100 Hz (was 10), SSB 1 kHz.
const CW_STEP_HZ = 100;
const SSB_STEP_HZ = 1_000;

/** Automatic step by band class and mode family. */
export const TUNING_STEP_TABLE: readonly TuningStepRule[] = [
  // CW/SSB rows carry the owner's rulings; the rest keep historical defaults.
  { band: 'broadcast', family: 'cw', stepHz: CW_STEP_HZ },
  { band: 'broadcast', family: 'ssb', stepHz: SSB_STEP_HZ },
  { band: 'broadcast', family: 'rtty', stepHz: 100 },
  { band: 'broadcast', family: 'am', stepHz: 1_000 },
  { band: 'broadcast', family: 'fm', stepHz: 25_000 },
  { band: 'broadcast', family: 'dv', stepHz: 1_000 },
  { band: 'broadcast', family: 'other', stepHz: 1_000 },
  { band: 'hf', family: 'cw', stepHz: CW_STEP_HZ },
  { band: 'hf', family: 'ssb', stepHz: SSB_STEP_HZ },
  { band: 'hf', family: 'rtty', stepHz: 100 },
  { band: 'hf', family: 'am', stepHz: 1_000 },
  { band: 'hf', family: 'fm', stepHz: 25_000 },
  { band: 'hf', family: 'dv', stepHz: 1_000 },
  { band: 'hf', family: 'other', stepHz: 1_000 },
  { band: 'vhf-up', family: 'cw', stepHz: CW_STEP_HZ },
  { band: 'vhf-up', family: 'ssb', stepHz: SSB_STEP_HZ },
  { band: 'vhf-up', family: 'rtty', stepHz: 100 },
  { band: 'vhf-up', family: 'am', stepHz: 1_000 },
  { band: 'vhf-up', family: 'fm', stepHz: 25_000 },
  { band: 'vhf-up', family: 'dv', stepHz: 1_000 },
  { band: 'vhf-up', family: 'other', stepHz: 1_000 },
];

const DEFAULT_STEP = 1_000;

export function defaultStepFor(family: TuningModeFamily, band: TuningBandClass): number {
  return TUNING_STEP_TABLE.find((row) => row.family === family && row.band === band)?.stepHz ?? DEFAULT_STEP;
}

/** Remembered manual steps, keyed `${band}:${family}`. Plain data, mutated in place. */
type RememberedSteps = Record<string, number>;

function _rememberedKey(band: TuningBandClass, family: TuningModeFamily): string {
  return `${band}:${family}`;
}

/** Parse persisted remembered steps, ignoring bad JSON, unknown keys and out-of-list steps. */
export function parseRememberedSteps(raw: unknown): RememberedSteps {
  if (typeof raw !== 'string') {
    return {};
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return {};
  }
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return {};
  }
  const out: RememberedSteps = {};
  for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
    const [band, family] = key.split(':');
    if (band !== 'broadcast' && band !== 'hf' && band !== 'vhf-up') {
      continue;
    }
    if (!(MODE_FAMILIES as readonly string[]).includes(family)) {
      continue;
    }
    if (typeof value !== 'number' || !(TUNING_STEPS as readonly number[]).includes(value)) {
      continue;
    }
    out[key] = value;
  }
  return out;
}

function _storage(): Storage | null {
  return typeof globalThis.localStorage?.getItem === 'function' ? globalThis.localStorage : null;
}

function _readStoredStep(): number {
  const raw = _storage()?.getItem(STORAGE_STEP_KEY);
  if (!raw) {
    return DEFAULT_STEP;
  }
  const parsed = Number(raw);
  return (TUNING_STEPS as readonly number[]).includes(parsed) ? parsed : DEFAULT_STEP;
}

function _readStoredAutoStep(): boolean {
  const raw = _storage()?.getItem(STORAGE_AUTO_KEY);
  if (raw == null) {
    return true;
  }
  return raw !== 'false';
}

function _readRememberedSteps(): RememberedSteps {
  return parseRememberedSteps(_storage()?.getItem(STORAGE_REMEMBERED_KEY) ?? null);
}

function _persistLocal(): void {
  try {
    const storage = _storage();
    if (!storage) {
      return;
    }
    storage.setItem(STORAGE_STEP_KEY, String(_step));
    storage.setItem(STORAGE_AUTO_KEY, String(_autoStep));
    storage.setItem(STORAGE_REMEMBERED_KEY, JSON.stringify(_remembered));
  } catch {
    // Storage unavailable (private mode, quota) is not an error.
  }
}

function _persistState(): void {
  _persistLocal();
  _syncToCompanion(_step);
}

/** Notify the companion (if present). Supervisor-gated: an ungated PUT logs a console error (MOR-2242). */
function _syncToCompanion(hz: number): void {
  if (!localSupervisorAdvertised()) {
    return;
  }
  fetch('/api/local/v1/rc28/tuning-step', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tuning_step_hz: hz }),
  }).catch(() => {
    // Companion not running or endpoint not available — ignore.
  });
}

let _step = $state(_readStoredStep());
let _autoStep = $state(_readStoredAutoStep()); // auto-select step based on mode and band
let _remembered: RememberedSteps = _readRememberedSteps();

// Sync initial step to companion on load.
_syncToCompanion(_readStoredStep());

function _currentPair(): { band: TuningBandClass; family: TuningModeFamily } | null {
  const s = radio.current;
  const rx = s?.active === 'SUB' ? s?.sub : s?.main;
  const mode = rx?.mode ?? '';
  const freqHz = rx?.freqHz ?? 0;
  if (!mode || !(freqHz > 0)) {
    return null;
  }
  return { band: resolveBandClass(freqHz), family: resolveModeFamily(mode) };
}

function _rememberCurrentPair(hz: number): void {
  const pair = _currentPair();
  if (!pair) {
    return;
  }
  _remembered[_rememberedKey(pair.band, pair.family)] = hz;
}

/** The automatic step for a mode and frequency: remembered, else table default ('other' for unknown modes). */
export function resolveAutoStep(mode: string, freqHz: number): number {
  if (!mode || !(freqHz > 0)) {
    return DEFAULT_STEP;
  }
  const band = resolveBandClass(freqHz);
  const family = resolveModeFamily(mode);
  return _remembered[_rememberedKey(band, family)] ?? defaultStepFor(family, band);
}

export function getTuningStep(): number {
  return _step;
}

/** A manual step: remembered for the current pair, in force while AUTO is on; one fixed step while AUTO is off. */
export function setTuningStep(hz: number): void {
  if (!(TUNING_STEPS as readonly number[]).includes(hz)) {
    return;
  }
  _rememberCurrentPair(hz);
  _step = hz;
  _persistState();
}

/** Companion-originated step: remembered like a browser STEP press, AUTO stays on. Stored locally, never PUT back (no echo). */
export function setTuningStepFromCompanion(hz: number): void {
  if (!(TUNING_STEPS as readonly number[]).includes(hz)) {
    return;
  }
  if (_step === hz) {
    return; // no change — and no echo back
  }
  _rememberCurrentPair(hz);
  _step = hz;
  _persistLocal();
}

export function setAutoStep(on: boolean): void {
  _autoStep = on;
  if (on) {
    const pair = _currentPair();
    if (pair) {
      _step = _remembered[_rememberedKey(pair.band, pair.family)] ?? defaultStepFor(pair.family, pair.band);
    }
  }
  _persistState();
}

export function isAutoStep(): boolean {
  return _autoStep;
}

/** Driver entry: apply the automatic step unless AUTO is off, the pair is unknown, or the step is unchanged. */
export function driveAutoStep(mode: string, freqHz: number): void {
  if (!_autoStep) {
    return;
  }
  if (!mode || !(freqHz > 0)) {
    return;
  }
  const target = resolveAutoStep(mode, freqHz);
  if (target === _step) {
    return;
  }
  _step = target;
  _persistState();
}

export function adjustTuningStep(direction: 'up' | 'down'): number {
  const idx = (TUNING_STEPS as readonly number[]).indexOf(_step);
  if (idx < 0) {
    _step = DEFAULT_STEP;
    _persistState();
    return _step;
  }
  const nextIdx = direction === 'down'
    ? Math.max(0, idx - 1)
    : Math.min(TUNING_STEPS.length - 1, idx + 1);
  setTuningStep(TUNING_STEPS[nextIdx]);
  return _step;
}

/** Snap a frequency to the nearest step boundary (display/tuning UI only). */
export function snapToStep(freqHz: number): number {
  if (_step <= 0) return freqHz;
  return Math.round(freqHz / _step) * _step;
}

/** Format step for display */
export function formatStep(hz: number): string {
  if (hz >= 1_000_000) return `${hz / 1_000_000}MHz`;
  if (hz >= 1_000) return `${hz / 1_000}kHz`;
  return `${hz}Hz`;
}

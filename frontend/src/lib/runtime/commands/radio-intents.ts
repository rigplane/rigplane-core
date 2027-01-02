import { acknowledgeCommand, applyCommandLifecycleProjection, applyCommandReconciliation, beginCommand, cancelPendingCommands, failCommand, getCommandLifecycle, getCommandLifecycles, isCommandLifecycleSuperseded, isDirectVfoSlot, isReportedCommandOutdated, markCommandDispatched, type CommandLifecycle } from '$lib/stores/commands.svelte';
import { makeCommandId } from '$lib/types/protocol';
import * as controlTransport from '$lib/transport/ws-client';
import { getControlSession, onCommandDelivery, onControlSessionTransition, sendCommand } from '$lib/transport/ws-client';

type FieldKind = 'boolean' | 'integer' | 'normalized' | 'normalized-unit' | 'number' | 'receiver' | 'string' | 'tuning-source' | 'vfo' | 'vfo-slot';
type FieldSpec = FieldKind | `${FieldKind}?`;
type IntentSpec = { names: readonly string[]; params: Readonly<Record<string, FieldSpec>> };

const intentSpecs = [
  { names: ['cw_auto_tune', 'scan_stop', 'vfo_equalize', 'vfo_swap'], params: {} },
  // MOR-6205: a grouped radio clears the group AND the channel the window
  // chose (the server refuses a group-less clear there); a channel-listed
  // radio keeps the bare channel.
  { names: ['memory_clear'], params: { channel: 'integer', group: 'integer?' } },
  // MOR-6205: Store is ONE addressed write now — `{channel}` on a radio
  // without groups, `{channel, group}` on a grouped one. The channel stays
  // optional only for the old window's bare write; the new window always
  // names the slot.
  { names: ['memory_write'], params: { channel: 'integer?', group: 'integer?' } },
  { names: ['memory_to_vfo'], params: { channel: 'integer' } },
  { names: ['set_memory_mode'], params: { channel: 'integer?', group: 'integer?', recall: 'boolean?', source: 'tuning-source?' } },
  { names: [
    'set_antenna_1', 'set_antenna_2', 'set_compressor', 'set_dial_lock', 'set_dual_watch',
    'set_main_sub_tracking', 'set_monitor', 'set_powerstat', 'set_rit_status', 'set_rit_tx_status',
    'set_rx_antenna_ant1', 'set_rx_antenna_ant2', 'set_scope_during_tx', 'set_scope_hold', 'set_split', 'set_vox',
  ], params: { on: 'boolean' } },
  // MOR-2583 PR2: the server owns monitor MUTE (saved AF lives in the
  // server process and survives a page reload); the page only sends the
  // intent, exactly like the other top-level boolean commands above.
  { names: ['set_monitor_mute'], params: { on: 'boolean' } },
  { names: ['set_auto_notch', 'set_digisel', 'set_ip_plus', 'set_manual_notch', 'set_narrow', 'set_nb', 'set_nr', 'set_twin_peak'], params: { on: 'boolean', receiver: 'receiver' } },
  // MOR-2111 PR2 — the repeater tone family (OFF/TONE/TSQL selector + the
  // CTCSS tone frequency stepper). The receiver rides every command.
  { names: ['set_repeater_tone', 'set_repeater_tsql'], params: { on: 'boolean', receiver: 'receiver' } },
  { names: ['set_tone_freq', 'set_tsql_freq'], params: { freq: 'integer', receiver: 'receiver' } },
  { names: ['set_repeater_shift'], params: { direction: 'integer', receiver: 'receiver' } },
  { names: ['set_repeater_offset'], params: { offset_hz: 'integer', receiver: 'receiver' } },
  { names: [
    'set_anti_vox_gain', 'set_break_in_delay', 'set_compressor_level', 'set_drive_gain', 'set_mic_gain',
    'set_monitor_gain', 'set_nb_depth', 'set_nb_width', 'set_vox_delay', 'set_vox_gain',
  ], params: { level: 'integer' } },
  { names: ['set_af_level'], params: { level: 'normalized', receiver: 'receiver' } },
  { names: ['set_rf_power'], params: { level: 'number', level_unit: 'normalized-unit?' } },
  { names: ['set_nb_level', 'set_nr_level', 'set_preamp', 'set_rf_gain', 'set_squelch'], params: { level: 'integer', receiver: 'receiver' } },
  { names: ['set_cw_pitch', 'set_tuner_status'], params: { value: 'integer' } },
  { names: ['set_agc_time_constant', 'set_manual_notch_width', 'set_notch_filter', 'set_pbt_inner', 'set_pbt_outer'], params: { value: 'integer', receiver: 'receiver' } },
  { names: ['set_agc', 'set_apf', 'set_data_mode'], params: { mode: 'integer', receiver: 'receiver' } },
  { names: ['set_data_off_mod_input', 'set_data1_mod_input', 'set_data2_mod_input', 'set_data3_mod_input'], params: { source: 'integer' } },
  { names: ['set_break_in', 'scan_set_resume', 'set_scope_mode'], params: { mode: 'integer' } },
  { names: ['scan_set_df_span'], params: { span: 'integer' } },
  { names: ['set_key_speed', 'set_scope_speed'], params: { speed: 'integer' } },
  { names: ['scan_start'], params: { type: 'integer' } },
  { names: ['set_attenuator'], params: { db: 'integer', receiver: 'receiver' } },
  { names: ['set_band'], params: { band: 'integer', receiver: 'receiver?' } },
  { names: ['set_dash_ratio'], params: { value: 'integer' } },
  { names: ['set_filter'], params: { filter: 'integer', receiver: 'receiver?' } },
  { names: ['set_filter_shape'], params: { shape: 'integer', receiver: 'receiver' } },
  { names: ['set_filter_width'], params: { width: 'integer', receiver: 'receiver?' } },
  // MOR-2535 follow-up: no `width` — the radio resolves its own default.
  { names: ['reset_filter_width'], params: { receiver: 'receiver?' } },
  { names: ['set_freq'], params: { freq: 'integer', receiver: 'receiver?' } },
  { names: ['set_vfo_freq'], params: {
    freq: 'integer', receiver: 'receiver', slot: 'vfo-slot',
    expected_active_slot: 'vfo-slot', provider_generation: 'integer',
  } },
  { names: ['set_if_shift'], params: { offset: 'integer', receiver: 'receiver' } },
  { names: ['set_mode'], params: { mode: 'string', filter: 'integer?', receiver: 'receiver?' } },
  { names: ['set_rit_frequency'], params: { freq: 'integer' } },
  { names: ['set_scope_center_type'], params: { center_type: 'integer' } },
  { names: ['set_scope_dual'], params: { dual: 'boolean' } },
  { names: ['set_scope_edge'], params: { edge: 'integer' } },
  { names: ['set_scope_rbw'], params: { rbw: 'integer' } },
  { names: ['set_scope_ref'], params: { ref: 'integer' } },
  { names: ['set_scope_vbw'], params: { narrow: 'boolean' } },
  { names: ['switch_scope_receiver'], params: { receiver: 'receiver' } },
  { names: ['set_vfo'], params: { vfo: 'vfo' } },
] as const satisfies readonly IntentSpec[];

type Spec = (typeof intentSpecs)[number];
type KindValue<K extends FieldKind> = K extends 'boolean' ? boolean : K extends 'normalized-unit' ? 'normalized' : K extends 'receiver' ? 0 | 1
  : K extends 'string' ? string : K extends 'tuning-source' ? 'vfo' | 'memory' : K extends 'vfo-slot' ? 'A' | 'B' | 'selected' | 'unselected'
    : K extends 'vfo' ? 'A' | 'B' | 'MAIN' | 'SUB' : number;
type RequiredKeys<S extends Readonly<Record<string, FieldSpec>>> = {
  [K in keyof S]-?: S[K] extends `${FieldKind}?` ? never : K
}[keyof S];
type OptionalKeys<S extends Readonly<Record<string, FieldSpec>>> = Exclude<keyof S, RequiredKeys<S>>;
type ParamsFor<S extends Readonly<Record<string, FieldSpec>>> = keyof S extends never ? Record<string, never> :
  { [K in RequiredKeys<S>]: KindValue<Extract<S[K], FieldKind>> }
  & { [K in OptionalKeys<S>]?: S[K] extends `${infer V extends FieldKind}?` ? KindValue<V> : never };
type MemoryModeParams =
  | { channel: number; group?: number; recall?: boolean; source?: never }
  | { source: 'vfo' | 'memory'; channel?: never; group?: never; recall?: never };
type IntentFromSpec<S extends Spec> = S extends unknown ? {
  [Name in S['names'][number]]: { name: Name; params: Name extends 'set_memory_mode' ? MemoryModeParams : ParamsFor<S['params']>; id?: string }
}[S['names'][number]] : never;
export type RadioIntent = IntentFromSpec<Spec>;
export type RadioIntentName = RadioIntent['name'];

const specEntries = intentSpecs.flatMap(({ names, params }) => names.map((name) => [name, params] as const));
export const RADIO_INTENT_NAMES = Object.freeze(specEntries.map(([name]) => name)) as readonly RadioIntentName[];
const specsByName = new Map<string, Readonly<Record<string, FieldSpec>>>(specEntries);
/** Read-only view of each intent's declared parameters: name -> kind, a trailing `?` marks it optional. */
export const RADIO_INTENT_PARAM_SPECS: Readonly<Record<string, Readonly<Record<string, string>>>> = Object.freeze(
  Object.fromEntries(specEntries.map(([name, params]) => [name, Object.freeze({ ...params })])),
);

export function isNormalizedLevel(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1;
}

function matchesValue(kind: FieldKind, value: unknown): boolean {
  if (kind === 'integer') return typeof value === 'number' && Number.isSafeInteger(value);
  if (kind === 'normalized') return isNormalizedLevel(value);
  if (kind === 'normalized-unit') return value === 'normalized';
  if (kind === 'number') return typeof value === 'number' && Number.isFinite(value);
  if (kind === 'boolean') return typeof value === 'boolean';
  if (kind === 'receiver') return value === 0 || value === 1;
  if (kind === 'vfo-slot') return value === 'A' || value === 'B' || value === 'selected' || value === 'unselected';
  if (kind === 'vfo') return value === 'A' || value === 'B' || value === 'MAIN' || value === 'SUB';
  if (kind === 'tuning-source') return value === 'vfo' || value === 'memory';
  return typeof value === 'string' && value.length > 0;
}

function matchesParams(spec: Readonly<Record<string, FieldSpec>>, params: Record<PropertyKey, unknown>): boolean {
  if (Reflect.ownKeys(params).some((key) => typeof key !== 'string' || !Object.prototype.hasOwnProperty.call(spec, key))) return false;
  return Object.entries(spec).every(([key, field]) => {
    const optional = field.endsWith('?');
    if (!Object.prototype.hasOwnProperty.call(params, key)) return optional;
    return matchesValue((optional ? field.slice(0, -1) : field) as FieldKind, params[key]);
  });
}

onCommandDelivery((event) => {
  if (event.kind === 'transport-sent') {
    if (event.eventEpoch !== getControlSession().epoch) return;
    markCommandDispatched(event.commandId, event.originalEpoch, event.eventEpoch);
    return;
  }
  if (event.cancelled) cancelPendingCommands(event.originalEpoch, event.error);
  else if (event.kind === 'ack') acknowledgeCommand(event.commandId, event.originalEpoch, event.eventEpoch);
  else if (event.kind === 'response-ok') {
    acknowledgeCommand(event.commandId, event.originalEpoch, event.eventEpoch, event.admittedLevel, event.admittedWidth);
    if (event.superseded && getCommandLifecycle(event.commandId, event.originalEpoch)?.advertised === true) {
      applyCommandLifecycleProjection({ commandId: event.commandId, kind: 'superseded',
        originalEpoch: event.originalEpoch, eventEpoch: event.eventEpoch }, getControlSession().epoch);
    }
  } else failCommand(event.commandId, event.originalEpoch, event.eventEpoch, event.error, event.errorCode);
});
if (Object.prototype.hasOwnProperty.call(controlTransport, 'onCommandLifecycleDelivery')) {
  controlTransport.onCommandLifecycleDelivery((event) => applyCommandLifecycleProjection(event, getControlSession().epoch));
}
if (Object.prototype.hasOwnProperty.call(controlTransport, 'onCommandReconciliationDelivery')) {
  controlTransport.onCommandReconciliationDelivery((event) => applyCommandReconciliation(event, getControlSession().epoch));
}

// Commands whose outcome the server can report. Asking again for the value
// already waiting on the same control and receiver sends nothing; a different
// value is sent and replaces the waiting one through `beginCommand`.
const OUTCOME_VALUE_KEYS = { set_nb: 'on', set_nr: 'on', set_agc: 'mode' } as const;

function waitingOutcomeCommand(name: keyof typeof OUTCOME_VALUE_KEYS, params: Record<PropertyKey, unknown>): CommandLifecycle | undefined {
  const key = OUTCOME_VALUE_KEYS[name];
  const receiver = params.receiver;
  const value = params[key];
  const epoch = getControlSession().epoch;
  for (const command of getCommandLifecycles()) {
    if (command.name !== name || isReportedCommandOutdated(command, epoch)) continue;
    if (command.status !== 'pending' && command.status !== 'acknowledged') continue;
    if (isCommandLifecycleSuperseded(command)) continue;
    if (command.params.receiver !== receiver || command.params[key] !== value) continue;
    return command;
  }
  return undefined;
}
onControlSessionTransition((transition) => {
  if (transition.state === 'disconnected') cancelPendingCommands(transition.epoch);
});

/** The control-session epoch `dispatchRadioIntent` itself reads (MOR-1425
 *  review B4) — exposed so callers outside this module (which must not
 *  import transport directly) can detect a reconnect mid-burst. */
export function currentControlSessionEpoch(): number {
  return getControlSession().epoch;
}

/**
 * MOR-5860: an operator notice on the transport's notification bus, the one
 * a server `{"type":"notification"}` frame arrives on. Exposed for the same
 * reason as `currentControlSessionEpoch`: a command module that refuses a
 * gesture must not import transport directly.
 */
export function notifyOperator(
  level: 'info' | 'warning' | 'error', message: string, code: string,
): void {
  controlTransport.emitLocalNotification(level, message, code);
}

export function dispatchRadioIntent(intent: RadioIntent): CommandLifecycle {
  return dispatchRadioIntentWithResult(intent).lifecycle;
}

export interface RadioIntentDispatchResult {
  readonly lifecycle: CommandLifecycle;
  /** Result of sendCommand; offline queueing can return false without failing the lifecycle.
   *  True for a repeat of a command still waiting: that one already carries the request. */
  readonly transportAccepted: boolean;
}

export function dispatchRadioIntentWithResult(intent: RadioIntent): RadioIntentDispatchResult {
  if (typeof intent !== 'object' || intent === null || Array.isArray(intent)) throw new TypeError('Invalid radio intent envelope');
  const candidate = intent as unknown as Record<PropertyKey, unknown>;
  if (Reflect.ownKeys(candidate).some((key) => typeof key !== 'string' || (key !== 'name' && key !== 'params' && key !== 'id'))) {
    throw new TypeError('Invalid radio intent envelope');
  }
  const name = candidate.name;
  if (typeof name !== 'string' || !specsByName.has(name)) throw new TypeError('Only a known non-PTT radio intent may be dispatched');
  const params = candidate.params;
  const paramsRecord = params as Record<PropertyKey, unknown>;
  if (typeof params !== 'object' || params === null || Array.isArray(params)
    || !matchesParams(specsByName.get(name)!, paramsRecord)
    || (name === 'set_vfo_freq'
      && !isDirectVfoSlot(paramsRecord.slot, paramsRecord.expected_active_slot, paramsRecord.receiver))
    || (name === 'set_memory_mode' && (Object.hasOwn(paramsRecord, 'source')
      ? Reflect.ownKeys(paramsRecord).length !== 1
      : !Object.hasOwn(paramsRecord, 'channel')))
    || (name === 'set_rf_power' && paramsRecord.level_unit === 'normalized'
      && !isNormalizedLevel(paramsRecord.level))
    || (candidate.id !== undefined && (typeof candidate.id !== 'string' || candidate.id.length === 0))) {
    throw new TypeError('Invalid radio intent envelope');
  }
  const id = (candidate.id as string | undefined) ?? makeCommandId();
  const originalEpoch = getControlSession().epoch;
  const advertised = (name === 'set_nb' || name === 'set_nr' || name === 'set_agc')
    && getControlSession().commandOutcomes?.includes(name) === true;
  if (advertised) {
    const waiting = waitingOutcomeCommand(name, paramsRecord);
    if (waiting) return { lifecycle: waiting, transportAccepted: true };
  }
  const lifecycle = beginCommand({
    id, name, params: params as Record<string, unknown>, originalEpoch,
    ...(advertised ? { advertised: true as const } : {}),
  });
  const wireParams = specsByName.get(name)?.level === 'normalized'
    ? { ...(params as Record<string, unknown>), level_unit: 'normalized' }
    : params as Record<string, unknown>;
  const transportAccepted = sendCommand(name, wireParams, id);
  return { lifecycle, transportAccepted };
}

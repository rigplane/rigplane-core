/**
 * IC-7610 per-DATA-group MOD-input source helpers (MOR-616).
 *
 * Pure constants and mappers shared by the runtime prop mappers
 * (`lib/runtime/props/panel-props`), the wiring duplicates
 * (`components-v2/wiring/state-adapter` / `command-bus`) and the
 * ModePanel dropdown.
 *
 * Source enum mirrors the radio's DATA OFF/1/2/3 MOD menu items
 * (CI-V `0x1A 05 00 0x91`-`0x94`, see `rigs/ic7610.toml`):
 * 0=MIC, 1=ACC, 2=MIC+ACC, 3=USB, 4=MIC+USB, 5=LAN.
 *
 * Backend contract (T1/MOR-615): the public `state_update` payload carries
 * the camelCase keys below (null until first readback) and the web control
 * handler accepts `set_data_off_mod_input` / `set_data1_mod_input` /
 * `set_data2_mod_input` / `set_data3_mod_input` with `{ source: int }`.
 */

import type { Capabilities } from '$lib/types/capabilities';

export interface ModInputOption {
  readonly value: number;
  readonly label: string;
}

/** The IC-7610's inputs. Other radios number them differently: read `caps.dataModeInputs`. */
export const MOD_INPUT_SOURCES: readonly ModInputOption[] = [
  { value: 0, label: 'MIC' },
  { value: 1, label: 'ACC' },
  { value: 2, label: 'MIC+ACC' },
  { value: 3, label: 'USB' },
  { value: 4, label: 'MIC+USB' },
  { value: 5, label: 'LAN' },
];

/**
 * Source value that routes network (web) audio into the modulator: the
 * number the server publishes for this radio (5 on the IC-7610, 3 on the
 * G7250), null when the audio route is not LAN or none is declared.
 */
export function requiredLanSource(
  caps: Pick<Capabilities, 'audioTxRoute' | 'audioTxRequiredModInputSource'> | null,
): number | null {
  return caps?.audioTxRoute === 'lan' ? caps.audioTxRequiredModInputSource ?? null : null;
}

/**
 * Whether the radio's MOD inputs can be read and set on this link. The server
 * drops `mod_input_routing` on a link that refuses them and publishes no
 * inputs there; DATA itself may be missing on a link that has them (the G7250
 * over LAN).
 */
export function modInputsOffered(caps: Pick<Capabilities, 'capabilities'> | null): boolean {
  const tags = caps?.capabilities ?? [];
  return tags.includes('data_mode') || tags.includes('mod_input_routing');
}

/** camelCase `ServerState` keys of the four DATA-group sources. */
export type ModInputStateKey =
  | 'dataOffModInput'
  | 'data1ModInput'
  | 'data2ModInput'
  | 'data3ModInput';

/** Backend SET-command names, indexable by data_mode group. */
export type ModInputCommand =
  | 'set_data_off_mod_input'
  | 'set_data1_mod_input'
  | 'set_data2_mod_input'
  | 'set_data3_mod_input';

const STATE_KEYS: readonly ModInputStateKey[] = [
  'dataOffModInput',
  'data1ModInput',
  'data2ModInput',
  'data3ModInput',
];

const COMMANDS: readonly ModInputCommand[] = [
  'set_data_off_mod_input',
  'set_data1_mod_input',
  'set_data2_mod_input',
  'set_data3_mod_input',
];

/** This radio's own label (`caps.dataModeInputs`) for a source value; null when unknown or unread. */
export function modInputSourceLabel(
  source: number | null | undefined,
  inputs: readonly ModInputOption[],
): string | null {
  return inputs.find((option) => option.value === source)?.label ?? null;
}

/** `ServerState` key for a receiver's data_mode group (out-of-range → DATA OFF). */
export function modInputStateKey(dataMode: number): ModInputStateKey {
  return STATE_KEYS[dataMode] ?? 'dataOffModInput';
}

/** SET-command name for a receiver's data_mode group (out-of-range → DATA OFF). */
export function modInputCommand(dataMode: number): ModInputCommand {
  return COMMANDS[dataMode] ?? 'set_data_off_mod_input';
}

import type { Capabilities } from '$lib/types/capabilities';
import type { DigitalVoicePublic, ServerState } from '$lib/types/state';

/**
 * FreeDV digital voice (RADE V2 receive, MOR-3139) — the ONE shared place
 * every surface that shows the radio mode list reads (ModePanel, the
 * semantic `FilterInstrumentHost` mode/standard-mode seats, the mobile
 * mode sheet, the VFO mode chip). No per-layout copies: each renderer
 * calls these helpers with the same capability flag and the same observed
 * state, so the button, the lit cell and the chip can never disagree.
 *
 * The radio itself stays on USB while FreeDV is on (the server puts it
 * there); `effectiveMode` is the display/commit-source selection the page
 * shows instead of the raw readback.
 */

/** The mode-list cell label. The radio protocol has no such mode. */
export const FREEDV_MODE_LABEL = 'FreeDV';

/** Server capability tag (`GET /api/v1/capabilities`, MOR-3139). */
export const DIGITAL_VOICE_CAPABILITY = 'digital_voice';

/** True when the station offers a working FreeDV decoder. */
export function hasDigitalVoice(caps: Capabilities | null | undefined): boolean {
  return caps?.capabilities?.includes(DIGITAL_VOICE_CAPABILITY) === true;
}

/** The published FreeDV record, or null while the server sends none. */
export function digitalVoiceRecord(state: ServerState | null | undefined): DigitalVoicePublic | null {
  const record = state?.digitalVoice;
  return record === undefined || record === null ? null : record;
}

/** True while the station decoder is switched on. */
export function isDigitalVoiceOn(state: ServerState | null | undefined): boolean {
  return digitalVoiceRecord(state)?.enabled === true;
}

/** Which receiver the decoder is switched on for (wire default 0). */
export function digitalVoiceReceiver(state: ServerState | null | undefined): 0 | 1 {
  return digitalVoiceRecord(state)?.receiver === 1 ? 1 : 0;
}

/**
 * The toast code for a `digitalVoiceSwitchedOff` notification's machine
 * `reason` (MOR-7151). The server only sends the notice for a failing
 * decoder (`provider_error`) and a receiver that is not in the RX stream
 * (`receiver_not_in_stream`) — never for timeouts or superseded mode
 * writes — so only those two map to a full translated toast. Anything
 * else (including the dead timeout/superseded reasons) returns null and
 * keeps the generic template: receivers tolerate the unknown.
 */
export function digitalVoiceSwitchedOffToast(
  reason: unknown,
): 'digitalVoiceDecoderFailed' | 'digitalVoiceReceiverNotInStream' | null {
  if (reason === 'provider_error') return 'digitalVoiceDecoderFailed';
  if (reason === 'receiver_not_in_stream') return 'digitalVoiceReceiverNotInStream';
  return null;
}

/**
 * The mode list with the FreeDV cell: inserted third, after the first
 * two voice modes, without moving any other row. Radios whose top row is
 * not USB/LSB get the same third position — the index is positional, not
 * name-matched. Returns the input unchanged without the capability (so a
 * panel rendered without it is byte-for-byte the panel of today).
 */
export function withFreeDvMode(modes: readonly string[], has: boolean): string[] {
  if (!has || modes.includes(FREEDV_MODE_LABEL)) return [...modes];
  const at = Math.min(2, modes.length);
  return [...modes.slice(0, at), FREEDV_MODE_LABEL, ...modes.slice(at)];
}

/**
 * What the page shows and lights as the current mode: `FreeDV` while the
 * decoder is on, the radio's observed mode otherwise. The observed value
 * keeps its unread sentinel untouched (callers pass `''`/null through).
 */
export function effectiveMode<T>(observed: T, state: ServerState | null | undefined): T | typeof FREEDV_MODE_LABEL {
  return isDigitalVoiceOn(state) ? FREEDV_MODE_LABEL : observed;
}

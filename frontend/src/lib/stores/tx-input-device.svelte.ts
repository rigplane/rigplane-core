/**
 * TX input device choice (MOR-5701): the browser audio input a TX capture
 * opens — the browser default microphone, or the device the operator picked
 * in the TX audio settings (for a digital-mode program such as JTDX, the
 * virtual audio cable it sends to).
 *
 * Kept per browser in localStorage, like the other client-side TX preference
 * (`tx-mic-processing.svelte.ts`). It is read when a capture starts
 * (`TxMic.start`), so a change applies from the next PTT and never touches a
 * capture that is already running.
 *
 * `deviceId` is the browser's own id of the device for this page, and the
 * browser keeps it only while it remembers the microphone permission, so a
 * saved id can go stale. The capture then opens the browser default and tells
 * the operator; the choice itself stays, because the device may simply be
 * unplugged, or the permission not granted again yet.
 */

export interface TxInputDeviceChoice {
  /** `MediaDeviceInfo.deviceId` of an `audioinput`, as the browser reports it for this page. */
  deviceId: string;
  /** The device's label when it was chosen: names it in the picker while the browser hides or loses it. */
  label: string;
}

/** localStorage key of the preference (a JSON `TxInputDeviceChoice`). */
export const TX_INPUT_DEVICE_KEY = 'rigplane:tx-input-device';

/**
 * Read a stored value through its parser. Only this shape is a choice;
 * anything else — an older write, a damaged entry — is "no choice", which is
 * the capture's default behaviour.
 */
export function parseTxInputDeviceChoice(raw: unknown): TxInputDeviceChoice | null {
  if (typeof raw !== 'object' || raw === null) return null;
  const deviceId = (raw as { deviceId?: unknown }).deviceId;
  if (typeof deviceId !== 'string' || deviceId === '') return null;
  const label = (raw as { label?: unknown }).label;
  return { deviceId, label: typeof label === 'string' ? label : '' };
}

function readStored(): TxInputDeviceChoice | null {
  if (typeof localStorage === 'undefined') return null;
  try {
    return parseTxInputDeviceChoice(JSON.parse(localStorage.getItem(TX_INPUT_DEVICE_KEY) ?? 'null'));
  } catch {
    return null;
  }
}

let choice = $state.raw<TxInputDeviceChoice | null>(readStored());
/** True when the browser's storage refused the choice: it applies to this page only. */
let saveFailed = $state(false);

export function getTxInputDevice(): TxInputDeviceChoice | null {
  return choice;
}

/**
 * True when the browser's storage refused the current choice, so the choice
 * applies to this page only: after a reload the capture goes by what was
 * stored before, or by no choice. The operator gets to know.
 */
export function getTxInputDeviceSaveFailed(): boolean {
  return saveFailed;
}

/** Save the choice; `null` returns to the browser default microphone. */
export function setTxInputDevice(next: TxInputDeviceChoice | null): void {
  choice = next;
  if (typeof localStorage === 'undefined') return;
  try {
    if (next === null) localStorage.removeItem(TX_INPUT_DEVICE_KEY);
    else localStorage.setItem(TX_INPUT_DEVICE_KEY, JSON.stringify(next));
    saveFailed = false;
  } catch {
    // The choice still applies on this page; it is said that it is not saved.
    saveFailed = true;
  }
}

/** Re-read the stored value (a page reload, in tests). */
export function reloadTxInputDeviceForTests(): void {
  choice = readStored();
  saveFailed = false;
}

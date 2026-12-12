/**
 * RX speech noise suppression preference (MOR-5469): the one switch for the
 * listening-only RNNoise stage the station applies to the audio THIS client
 * hears. It never touches the radio's own speaker, other clients or digital
 * program audio, and is sent to the station as `rx_noise_suppression`.
 *
 * Kept per browser/app origin in localStorage, default off, like
 * `tx-mic-processing.svelte.ts`. This is only the REQUEST: whether the station
 * actually applies it is the confirmed state the station reports in
 * `audio_format` (see `AudioManager.rxNoiseSuppression`).
 */

/** localStorage key of the preference ('1' on; anything else off). */
export const RX_NOISE_SUPPRESSION_KEY = 'rigplane:rx-noise-suppression';

function readStored(): boolean {
  if (typeof localStorage === 'undefined') return false;
  try {
    return localStorage.getItem(RX_NOISE_SUPPRESSION_KEY) === '1';
  } catch {
    return false;
  }
}

let requested = $state<boolean>(readStored());

export function getRxNoiseSuppressionRequested(): boolean {
  return requested;
}

export function setRxNoiseSuppressionRequested(next: boolean): void {
  requested = next;
  if (typeof localStorage === 'undefined') return;
  try {
    localStorage.setItem(RX_NOISE_SUPPRESSION_KEY, next ? '1' : '0');
  } catch {
    /* persistence is best-effort */
  }
}

/** Re-read the stored value (a page reload, in tests). */
export function reloadRxNoiseSuppressionForTests(): void {
  requested = readStored();
}

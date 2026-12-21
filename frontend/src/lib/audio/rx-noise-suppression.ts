import { writable } from 'svelte/store';

/** Shared with the desktop app window. Local storage uses 'true' and 'false'. */
export const RX_NOISE_SUPPRESSION_STORAGE_KEY = 'rigplane.rxNoiseSuppression';

export interface RxNoiseSuppressionAck {
  supported: boolean | null;
  applied: boolean;
  error: string | null;
  sampleRate: number | null;
}

export interface RxNoiseSuppressionState extends RxNoiseSuppressionAck {
  requested: boolean;
  pending: boolean;
  active: boolean;
  storageFailed: boolean;
}

const state = writable<RxNoiseSuppressionState>({
  requested: false, pending: false, active: false, storageFailed: false,
  supported: null, applied: false, error: null, sampleRate: null,
});
let setRequested: ((requested: boolean) => void) | undefined;

/** The listener's request and negotiated status for the RX panel and Settings. */
export const rxNoiseSuppression = {
  subscribe: state.subscribe,
  setRequested(requested: boolean): void {
    setRequested?.(requested);
  },
};

/** Attach the app's singleton audio manager to the local listener model. */
export function bindRxNoiseSuppression(request: (requested: boolean) => void) {
  setRequested = request;
  return state.set;
}

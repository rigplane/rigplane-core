import { writable } from 'svelte/store';

/** Shared with the desktop app window. Local storage uses 'true' and 'false'. */
export const RX_NOISE_SUPPRESSION_STORAGE_KEY = 'rigplane.rxNoiseSuppression';
export const RX_NOISE_SUPPRESSION_SETTINGS_STORAGE_KEY = 'rigplane.rxNoiseSuppressionSettings';
export const RX_NOISE_SUPPRESSION_TAG = 'rx_noise_suppression';
export const RX_NOISE_SUPPRESSION_SETTINGS_TAG = 'rx_noise_suppression_settings';

export interface RxNoiseSuppressionSettings {
  strength: number;
  pauseSuppression: number;
}

export const DEFAULT_RX_NOISE_SUPPRESSION_SETTINGS: Readonly<RxNoiseSuppressionSettings> = {
  strength: 100, pauseSuppression: 0,
};

export function noiseSuppressionPercent(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= 100
    ? value : fallback;
}

export interface RxNoiseSuppressionAck {
  supported: boolean | null;
  applied: boolean;
  error: string | null;
  sampleRate: number | null;
  channels: number | null;
}

export interface RxNoiseSuppressionState extends RxNoiseSuppressionAck {
  requested: boolean;
  pending: boolean;
  active: boolean;
  storageFailed: boolean;
  settings: Readonly<RxNoiseSuppressionSettings>;
}

const state = writable<RxNoiseSuppressionState>({
  requested: false, pending: false, active: false, storageFailed: false,
  supported: null, applied: false, error: null, sampleRate: null, channels: null,
  settings: DEFAULT_RX_NOISE_SUPPRESSION_SETTINGS,
});
let setRequested: ((requested: boolean) => void) | undefined;
let setSettings: ((settings: Partial<RxNoiseSuppressionSettings>) => void) | undefined;

/** The listener's request and negotiated status for the DSP surfaces. */
export const rxNoiseSuppression = {
  subscribe: state.subscribe,
  setRequested(requested: boolean): void {
    setRequested?.(requested);
  },
  setSettings(settings: Partial<RxNoiseSuppressionSettings>): void {
    setSettings?.(settings);
  },
};

/** Attach the app's singleton audio manager to the local listener model. */
export function bindRxNoiseSuppression(
  request: (requested: boolean) => void,
  settings: (settings: Partial<RxNoiseSuppressionSettings>) => void,
) {
  setRequested = request;
  setSettings = settings;
  return state.set;
}

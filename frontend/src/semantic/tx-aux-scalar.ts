import type { Snippet } from 'svelte';
import type { CommandScalarFeedback } from '../primitives/scalar/continuous-scalar.svelte';

// Lets a TX levels surface open the one microphone settings section owned by
// its layout, instead of mounting a second copy of the controls. Layouts that
// host the controls inline (the phone TX sheet) provide a focus move; layouts
// with a Settings dialog (desktop) open it at the transmit section.
export const TX_AUDIO_SETTINGS_CONTEXT = Symbol('tx-audio-settings');
export type OpenTxAudioSettings = () => void;

export const TX_AUX_LEVELS = [
  ['rfPower', 'RF power', 0, 1, 0.01, undefined],
  ['micGain', 'Mic gain', 0, 255, 1, undefined],
  ['driveGain', 'Drive gain', 0, 255, 1, undefined],
  ['voxGain', 'VOX gain', 0, 255, 1, undefined],
  ['antiVoxGain', 'Anti-VOX', 0, 255, 1, undefined],
  ['voxDelay', 'VOX delay', 0, 20, 1, (value: number) => `${(value * 0.1).toFixed(1)}s`],
  ['compressorLevel', 'COMP level', 0, 255, 1, undefined],
  ['monitorLevel', 'MON level', 0, 255, 1, undefined],
] as const;

export type TxAuxLevelField = (typeof TX_AUX_LEVELS)[number][0];

export const TX_AUX_FEEDBACK_LEVELS = [
  'micGain', 'driveGain', 'voxGain', 'antiVoxGain', 'voxDelay',
  'compressorLevel', 'monitorLevel',
] as const;

export type TxAuxFeedbackLevelField = (typeof TX_AUX_FEEDBACK_LEVELS)[number];
export type TxAuxLevelFeedback = Readonly<Record<
  TxAuxFeedbackLevelField,
  Readonly<CommandScalarFeedback>
>>;

export type TxAuxContinuousForm = 'hbar' | 'knob';

export interface TxAuxScalarPresentation {
  readonly form?: TxAuxContinuousForm;
  readonly compact?: boolean;
  readonly showLabel?: boolean;
  readonly showValue?: boolean;
  readonly variant?: 'modern' | 'hardware' | 'hardware-illuminated';
  /** Localized row label override (the TX LEVELS dialog); defaults to the row's own label. */
  readonly label?: string;
  /** Show the localized disabled reason as visible text under the row, not only as a tooltip. */
  readonly showDisabledReason?: boolean;
}

export type TxAuxScalarHandle = Snippet<[
  presentation?: Readonly<TxAuxScalarPresentation>,
]>;

export type TxAuxScalarHandles = Readonly<Record<TxAuxLevelField, TxAuxScalarHandle>>;

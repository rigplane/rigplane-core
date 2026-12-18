import { t } from '$lib/i18n';
import type { RadioHealthPublic } from '$lib/types/state';

export interface RadioHealthLabelInput {
  /**
   * `getRadioHealth()`; the cause and the readiness are required, and the
   * link and the failure the server named are read when present.
   */
  health: Pick<RadioHealthPublic, 'likelyCause' | 'readiness'>
    & Partial<Pick<RadioHealthPublic, 'radioLink' | 'lastError'>> | null;
  /** `getRigConnected()`. */
  rigConnected: boolean;
  /** `getRadioReady()`. */
  radioReady: boolean;
  /**
   * The link state the indicator shows: `getRadioLinkState()`, or
   * 'disconnected' while the radio is known to be powered off.
   */
  radioState: string;
}

/**
 * The reason the radio link is not healthy, or '' when no reason applies.
 * The catalog texts follow the active locale; a failure the server named
 * (`health.lastError`) is shown in the server's own words.
 */
export function deriveRadioHealthLabel(
  { health, rigConnected, radioReady, radioState }: RadioHealthLabelInput,
): string {
  switch (health?.likelyCause) {
    case 'radio_network_lost':
      return t('core.statusbar.health.radioLinkLost');
    case 'radio_not_responding':
      // MOR-5718: the link is up and nothing has answered since the server
      // named the failure. That sentence is what the operator must read —
      // the generic verdict read "radio response delayed" on a page whose
      // readouts stayed empty behind a rigctld closing the connection on
      // every query.
      if (health.lastError && health.radioLink === 'connected') {
        return health.lastError;
      }
      return health.readiness === 'delayed'
        ? t('core.statusbar.health.radioResponseDelayed')
        : t('core.statusbar.health.radioNotResponding');
    case 'radio_powered_off_likely':
      return t('core.statusbar.health.radioPoweredOff');
    case 'server_unreachable':
      return t('core.statusbar.health.serverUnreachable');
    case 'operator_disconnected':
      return t('core.statusbar.health.operatorDisconnected');
    case 'radio_session_busy':
      return t('core.statusbar.health.radioSessionBusy');
    default:
      // `connection.svelte.ts: radioLinkSteady` reads 'degraded' when the
      // transport is up but the rig or readiness fact is missing.
      if (!rigConnected && radioState === 'degraded') {
        return t('core.statusbar.health.rigOffline');
      }
      if (!radioReady && radioState === 'degraded') {
        return t('core.statusbar.health.radioNotReady');
      }
      return '';
  }
}

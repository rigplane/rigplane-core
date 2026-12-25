import { t } from '$lib/i18n';
import type { SMeterStop } from '$lib/radio/s-meter-stop';

/** The floating tooltip of an S-meter that stands still for a known reason (MOR-6252). */
export function sMeterStopTitle(stop: SMeterStop | undefined): string | undefined {
  return stop === undefined ? undefined : t('core.meters.sMeterStopped.agcOff');
}

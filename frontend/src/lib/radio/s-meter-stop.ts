import type { Capabilities } from '$lib/types/capabilities';
import type { ReceiverState } from '$lib/types/state';

/** Why a receiver's S-meter stands at its lowest value although nothing is broken. */
export type SMeterStop = 'agc-off';

/**
 * MOR-6252: some radios stop their S-meter while AGC is off, so the meter
 * looks dead. The profile names that AGC mode (`agcSMeterStopsMode`); a
 * reading above the lowest value shows that the meter still moves and is
 * never explained away.
 */
export function sMeterStop(
  caps: Capabilities | null | undefined,
  receiver: Partial<Pick<ReceiverState, 'agc' | 'sMeter'>> | null | undefined,
): SMeterStop | undefined {
  const mode = caps?.agcSMeterStopsMode;
  const reading = receiver?.sMeter;
  if (mode === undefined || receiver?.agc !== mode) return undefined;
  if (typeof reading !== 'number' || !Number.isFinite(reading)) return undefined;
  const points = caps?.meterCalibrations?.s_meter ?? [];
  const lowest = points.length > 0 ? Math.min(...points.map((point) => point.actual)) : 0;
  return reading <= lowest ? 'agc-off' : undefined;
}

/**
 * MOR-5701: the TX input device choice — no choice until the operator picks a
 * device, kept per browser, and read through a parser so that only the
 * store's own shape counts.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const KEY = 'rigplane:tx-input-device';
const load = () => import('../tx-input-device.svelte');

beforeEach(() => {
  vi.resetModules();
  localStorage.clear();
});

describe('TX input device choice', () => {
  it('is no choice until the operator picks a device, and stores nothing', async () => {
    const store = await load();
    expect(store.getTxInputDevice()).toBeNull();
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('persists the choice and restores it on the next load', async () => {
    const first = await load();
    const chosen = { deviceId: 'cable-out', label: 'CABLE Output (VB-Audio Virtual Cable)' };
    first.setTxInputDevice(chosen);
    expect(first.getTxInputDevice()).toEqual(chosen);
    expect(JSON.parse(localStorage.getItem(KEY)!)).toEqual(chosen);

    const second = await load();
    expect(second.getTxInputDevice()).toEqual(chosen);

    second.setTxInputDevice(null);
    expect(second.getTxInputDevice()).toBeNull();
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('reads anything but its own shape as no choice', async () => {
    localStorage.setItem(KEY, 'cable-out');
    expect((await load()).getTxInputDevice()).toBeNull();
    localStorage.setItem(KEY, '{"label":"CABLE Output"}');
    expect((await load()).getTxInputDevice()).toBeNull();
    localStorage.setItem(KEY, '{not json');
    expect((await load()).getTxInputDevice()).toBeNull();
  });

  it('reads the stored value through its parser, and names its key', async () => {
    const { parseTxInputDeviceChoice, TX_INPUT_DEVICE_KEY } = await load();
    expect(TX_INPUT_DEVICE_KEY).toBe(KEY);
    expect(parseTxInputDeviceChoice({ deviceId: 'cable-out', label: 'CABLE Output' }))
      .toEqual({ deviceId: 'cable-out', label: 'CABLE Output' });
    // A missing label is no reason to lose the device.
    expect(parseTxInputDeviceChoice({ deviceId: 'cable-out' }))
      .toEqual({ deviceId: 'cable-out', label: '' });
    expect(parseTxInputDeviceChoice({ deviceId: 'cable-out', label: 7 }))
      .toEqual({ deviceId: 'cable-out', label: '' });
    for (const raw of [null, 'cable-out', [], {}, { deviceId: '' }, { deviceId: 42 }]) {
      expect(parseTxInputDeviceChoice(raw)).toBeNull();
    }
  });
});

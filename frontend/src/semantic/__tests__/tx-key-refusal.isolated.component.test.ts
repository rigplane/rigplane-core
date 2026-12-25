/**
 * MOR-6189 — two states the key now admits without a release owed: an RF
 * reading not observed yet, and a latched server fault. The server decides:
 * the press goes out, and a refusal is shown in plain words and logged.
 * Real surface, controller and browser dependencies; only the transport is
 * faked.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { fromStore, readable } from 'svelte/store';

const h = vi.hoisted(() => ({
  document: null as unknown,
  notify: vi.fn(),
  submit: vi.fn(),
}));
vi.mock('$lib/stores/managed-transmit.svelte', () => ({
  managedTransmitSnapshot: () => h.document,
  managedTransmitIsStale: () => false,
  managedTransmitRemainingMs: () => null,
  refreshManagedTransmit: async () => {},
  invalidateManagedTransmit: () => {},
  submitManagedTransmit: h.submit,
  setManagedTransmitTot: async () => {},
  managedTransmitAppliedRevision: () => 0,
}));
vi.mock('$lib/runtime/adapters/tx-adapter', () => ({ getTxAudioControl: () => ({
  onTxAudioDied: () => () => {}, startManagedTx: async () => null, stopLocalAudio: () => {},
}) }));
vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: () => true,
  emitLocalNotification: h.notify,
  onCommandDelivery: () => () => {},
  onControlSessionTransition: () => () => {},
  onMessage: () => () => {},
  getControlSession: () => ({ state: 'connected', epoch: 1 }),
}));

import RxTxSurface from '../RxTxSurface.svelte';
import { topologyFixtures } from '../fixtures/topologies';
import { createManagedBrowserDependencies } from '$lib/runtime/tx-controller/browser-dependencies';
import { ManagedTxController } from '$lib/runtime/tx-controller/managed-controller';
import { ManagedTransmitError } from '$lib/transport/managed-transmit-client';
import { validateManagedTransmitDocument, type ManagedTransmitIntent } from '$lib/types/managed-transmit';
import { messageFromReasonCode } from '$lib/i18n';
import { setRadioReady } from '$lib/stores/connection.svelte';

const documentFor = (
  lastError: string | null,
  observedPtt: 'off' | 'unknown',
  intent: ManagedTransmitIntent = { kind: 'rx' },
) =>
  validateManagedTransmitDocument({
    schemaVersion: 1,
    sampledAt: '2026-12-22T00:00:00Z',
    managedTransmit: {
      status: 'available', intent, releaseRequired: false, lastError,
      notice: null, txReadback: 'supported', lastActuation: null, abortErrors: [],
      tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
    },
    txObservation: { observedPtt },
  });

const STATES = [
  ['no RF reading yet', null, 'unknown'],
  ['a latched server fault', 'on-timeout', 'off'],
] as const;

let target: HTMLDivElement;
beforeEach(() => {
  setRadioReady(true);
  target = document.createElement('div');
  document.body.appendChild(target);
  h.notify.mockReset();
  h.submit.mockReset();
});
afterEach(() => { target.remove(); });

async function press(run: (key: HTMLButtonElement, controller: ManagedTxController) => Promise<void>): Promise<void> {
  const browser = createManagedBrowserDependencies();
  const controller = new ManagedTxController(browser.dependencies);
  const tx = fromStore(readable(controller.snapshot(), (set) => controller.subscribe(set)));
  const component = mount(RxTxSurface, { target, props: {
    view: topologyFixtures['1/single'], get tx() { return tx.current; }, momentary: false,
    onPttDown: vi.fn(), onPttUp: vi.fn(), onRequestUnkey: vi.fn(),
    onRequestKey: () => { controller.transmitOn(); },
  } });
  flushSync();
  try {
    const key = target.querySelector('[data-testid="rx-tx-key"]') as HTMLButtonElement;
    expect(key.disabled).toBe(false);
    key.click();
    await run(key, controller);
  } finally {
    unmount(component);
    controller.dispose();
  }
}

describe('MOR-6189 — the server decides about a press in these two states', () => {
  it.each(STATES)('%s: the press goes out', async (_name, lastError, observedPtt) => {
    h.document = documentFor(lastError, observedPtt);
    h.submit.mockResolvedValue('accepted');
    await press(() => vi.waitFor(() => expect(h.submit).toHaveBeenCalledExactlyOnceWith('transmit_on')));
    expect(h.notify).not.toHaveBeenCalled();
  });

  it.each(STATES)('%s: a refused press shows the reason and logs it', async (_name, lastError, observedPtt) => {
    h.document = documentFor(lastError, observedPtt);
    h.submit.mockRejectedValue(new ManagedTransmitError('radio_refused', 409));
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    try {
      await press(() => vi.waitFor(() => expect(h.notify).toHaveBeenCalledExactlyOnceWith(
        'error', messageFromReasonCode('txRadioRefused'), 'txRadioRefused',
      )));
      expect(messageFromReasonCode('txRadioRefused')).toBe('The radio refused to transmit.');
      expect(warn).toHaveBeenCalledWith('[tx] Latch start refused: radio_refused');
    } finally { warn.mockRestore(); }
  });
});

it('shows the generic error and clears the transmit control after a refused key', async () => {
  h.document = documentFor(null, 'off');
  let refuse!: (error: ManagedTransmitError) => void;
  h.submit.mockReturnValueOnce(new Promise((_resolve, reject) => { refuse = reject; }));
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  try {
    await press(async (key, controller) => {
      await vi.waitFor(() => expect(h.submit).toHaveBeenCalledExactlyOnceWith('transmit_on'));
      h.document = documentFor(null, 'off', { kind: 'transmit' });
      await controller.refresh();
      flushSync();
      expect(key.getAttribute('aria-pressed')).toBe('true');

      h.document = documentFor(null, 'off');
      refuse(new ManagedTransmitError('other', 409));
      await vi.waitFor(() => {
        flushSync();
        expect(h.notify).toHaveBeenCalledExactlyOnceWith(
          'error', 'The station could not start transmission.', 'txStartRefused',
        );
        expect(key.getAttribute('aria-pressed')).toBe('false');
      });
    });
  } finally { warn.mockRestore(); }
});

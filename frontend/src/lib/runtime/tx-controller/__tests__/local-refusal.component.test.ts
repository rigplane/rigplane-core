import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { createManagedBrowserDependencies } from '../browser-dependencies';
import { ManagedTxController } from '../managed-controller';
import { invalidateManagedTransmit, receiveManagedTransmitSnapshot } from '$lib/stores/managed-transmit.svelte';
import { setLocale, messageFromReasonCode } from '$lib/i18n';
import RefusalSurface from './support/RefusalSurface.svelte';

const h = vi.hoisted(() => ({ notify: vi.fn(), start: vi.fn(async () => null) }));
vi.mock('$lib/transport/ws-client', () => ({
  getControlSession: () => ({ state: 'connected', epoch: 4 }),
  emitLocalNotification: h.notify, onMessage: () => () => {},
  onCommandDelivery: () => () => {}, onControlSessionTransition: () => () => {},
  sendCommand: vi.fn(),
}));
vi.mock('$lib/runtime/adapters/tx-adapter', () => ({ getTxAudioControl: () => ({
  startManagedTx: h.start, stopLocalAudio: () => {}, onTxAudioDied: () => () => {},
}) }));

afterEach(() => { vi.restoreAllMocks(); });
describe('PTT refusal presentation (MOR-4934)', () => {
  it.each([false, true])('reports an enabled-click race and visibly explains a stale disabled button (standard=%s)', async (standard) => {
    setLocale('en-US');
    invalidateManagedTransmit();
    receiveManagedTransmitSnapshot({
      schemaVersion: 1, sampledAt: '2026-11-28T00:00:00Z',
      managedTransmit: {
        status: 'available', intent: { kind: 'rx' }, releaseRequired: false, lastError: null,
        lastActuation: null, abortErrors: [],
        tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
      }, txObservation: { observedPtt: 'off' },
    });
    const browser = createManagedBrowserDependencies();
    const refresh = vi.spyOn(browser.dependencies, 'refresh').mockImplementation(() => new Promise<void>(() => {}));
    const submit = vi.spyOn(browser.dependencies, 'submit');
    vi.spyOn(console, 'info').mockImplementation(() => {});
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    h.notify.mockClear(); h.start.mockClear();
    const controller = new ManagedTxController(browser.dependencies);
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(RefusalSurface, { target, props: { controller, standard } });
    flushSync();
    const key = target.querySelector('[data-testid="rx-tx-key"]') as HTMLButtonElement;
    const unkey = target.querySelector('[data-testid="rx-tx-unkey"]') as HTMLButtonElement;
    try {
      expect(key.disabled).toBe(false);
      invalidateManagedTransmit();
      expect(key.disabled).toBe(false);
      key.click();
      expect(h.notify).toHaveBeenCalledExactlyOnceWith(
        'error', messageFromReasonCode('txAuthorityUnavailable'), 'txAuthorityUnavailable',
      );
      expect(refresh).toHaveBeenCalledTimes(1);
      expect(submit).not.toHaveBeenCalled();
      expect(h.start).not.toHaveBeenCalled();
      flushSync();
      expect(key.disabled).toBe(true);
      expect(unkey.disabled).toBe(false);
      const reason = target.querySelector('[data-reason="authority_unavailable"]') as HTMLElement;
      expect(reason).not.toBeNull();
      expect(reason.textContent).toBe(messageFromReasonCode('txAuthorityUnavailable'));
      expect(reason.closest('.sr-only, [hidden]')).toBeNull();
      expect(getComputedStyle(reason).display).not.toBe('none');
      const description = document.getElementById(key.getAttribute('aria-describedby')!);
      expect(description?.textContent).toContain(messageFromReasonCode('txAuthorityUnavailable'));
    } finally {
      await unmount(component); controller.dispose(); browser.dispose(); target.remove();
    }
  });
});

describe('MOR-4934 option B — no fault line at startup', () => {
  const freshSnapshot = () => ({
    schemaVersion: 1 as const, sampledAt: '2026-11-28T00:00:01Z',
    managedTransmit: {
      status: 'available' as const, intent: { kind: 'rx' as const }, releaseRequired: false, lastError: null,
      lastActuation: null, abortErrors: [],
      tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
    }, txObservation: { observedPtt: 'off' as const },
  });
  function setup() {
    setLocale('en-US');
    h.notify.mockClear(); h.start.mockClear();
    invalidateManagedTransmit();
    const browser = createManagedBrowserDependencies();
    const controller = new ManagedTxController(browser.dependencies);
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(RefusalSurface, { target, props: { controller, standard: false } });
    flushSync();
    return { browser, controller, target, component };
  }
  async function teardown(s: ReturnType<typeof setup>): Promise<void> {
    await unmount(s.component); s.controller.dispose(); s.browser.dispose(); s.target.remove();
  }
  const faultLine = (target: HTMLElement): HTMLElement | null =>
    target.querySelector('[data-reason="authority_unavailable"]');

  it('startup without a fresh snapshot shows no visible line (button still disabled and explained)', async () => {
    const s = setup();
    try {
      const key = s.target.querySelector('[data-testid="rx-tx-key"]') as HTMLButtonElement;
      expect(key.disabled).toBe(true);
      expect(faultLine(s.target)).toBeNull();
      const description = document.getElementById(key.getAttribute('aria-describedby')!);
      expect(description?.textContent).toContain(messageFromReasonCode('txAuthorityUnavailable'));
    } finally {
      await teardown(s);
    }
  });

  it('fresh then stale shows the line without any press', async () => {
    const s = setup();
    try {
      vi.spyOn(s.browser.dependencies, 'refresh').mockResolvedValue(undefined);
      receiveManagedTransmitSnapshot(freshSnapshot());
      await s.controller.refresh();
      flushSync();
      expect(faultLine(s.target)).toBeNull();
      invalidateManagedTransmit();
      await s.controller.refresh();
      flushSync();
      const reason = faultLine(s.target) as HTMLElement;
      expect(reason).not.toBeNull();
      expect(reason.textContent).toBe(messageFromReasonCode('txAuthorityUnavailable'));
      expect(reason.closest('.sr-only, [hidden]')).toBeNull();
    } finally {
      await teardown(s);
    }
  });

  it('a refused press shows the line even before the first snapshot', async () => {
    const s = setup();
    try {
      // The key button is disabled at startup, so this drives the same
      // `transmitOn` the key button calls once enabled (the enabled-click
      // race reaches it the same way).
      expect(faultLine(s.target)).toBeNull();
      vi.spyOn(s.browser.dependencies, 'refresh')
        .mockImplementation(() => new Promise<void>(() => {}));
      s.controller.transmitOn();
      expect(h.notify).toHaveBeenCalledExactlyOnceWith(
        'error', messageFromReasonCode('txAuthorityUnavailable'), 'txAuthorityUnavailable',
      );
      flushSync();
      const reason = faultLine(s.target) as HTMLElement;
      expect(reason).not.toBeNull();
      expect(reason.textContent).toBe(messageFromReasonCode('txAuthorityUnavailable'));
    } finally {
      await teardown(s);
    }
  });
});

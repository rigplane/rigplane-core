/**
 * MOR-4934 P1-2 — end-to-end refusal and recovery through the real wiring.
 *
 * The isolated refusal tests replace `ManagedTransmitClient` and
 * `emitLocalNotification`, so nothing there proves that a stale press drives
 * a recovery HTTP GET, that a refusal notification actually renders, or that
 * a second UI press reaches the command API. This test keeps every seam
 * real — the mounted `RxTxSurface` UI wiring, the real `ManagedTxController`
 * with real browser dependencies, the real `ManagedTransmitClient`, the real
 * `ws-client` notification bus, and the real `Toast` renderer — and fakes
 * only the network boundary (`fetch`) plus the microphone/hardware boundary
 * (`tx-adapter`, whose stub reports audio ready without touching hardware).
 *
 * The fake GET reply is a `ManagedTransmitDocument` (the shared producer
 * type the real client validates at runtime); its shape is what the real
 * Python handler returns, pinned by
 * `tests/test_managed_tx_http_route.py::test_get_projects_one_authority_snapshot_and_separate_observation`.
 *
 * Flow: stale press -> visible refusal -> exactly one recovery GET -> no
 * automatic ON replay -> second UI press POSTs `transmit_on`.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { ManagedTransmitDocument } from '$lib/types/managed-transmit';
import { createManagedBrowserDependencies } from '../browser-dependencies';
import { ManagedTxController } from '../managed-controller';
import {
  invalidateManagedTransmit,
  receiveManagedTransmitSnapshot,
} from '$lib/stores/managed-transmit.svelte';
import { messageFromReasonCode, setLocale } from '$lib/i18n';
import RefusalSurface from './support/RefusalSurface.svelte';
import Toast from '../../../../components/shared/Toast.svelte';

vi.mock('$lib/runtime/adapters/tx-adapter', () => ({
  getTxAudioControl: () => ({
    startManagedTx: startAudio,
    stopLocalAudio: () => {},
    onTxAudioDied: () => () => {},
  }),
}));
const startAudio = vi.fn(async (): Promise<string | null> => null);

// Same jsdom Web Animations stub as the Toast controller-errors test:
// Svelte's `fly` transition needs `element.animate(...)` with completion.
if (typeof (Element.prototype as unknown as { animate?: unknown }).animate !== 'function') {
  (Element.prototype as unknown as { animate: unknown }).animate = function animate(
    _keyframes: unknown,
    options?: number | { duration?: number },
  ): Animation {
    const duration = typeof options === 'number' ? options : (options?.duration ?? 0);
    const fake = {
      playState: 'running' as AnimationPlayState,
      currentTime: 0,
      onfinish: null as (() => void) | null,
      oncancel: null as (() => void) | null,
      cancel() {
        fake.playState = 'idle';
      },
      finish() {
        fake.playState = 'finished';
        fake.onfinish?.();
      },
      addEventListener() {},
      removeEventListener() {},
    };
    setTimeout(() => {
      if (fake.playState === 'running') {
        fake.playState = 'finished';
        fake.onfinish?.();
      }
    }, duration);
    return fake as unknown as Animation;
  };
}

/** Fresh RX idle document in the handler's shape (see the header note). */
const rxDocument = (sampledAt: string): ManagedTransmitDocument => ({
  schemaVersion: 1,
  sampledAt,
  managedTransmit: {
    status: 'available',
    intent: { kind: 'rx' },
    releaseRequired: false,
    lastError: null,
    lastActuation: null,
    abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt: 'off' },
});

const getCalls = (fetchMock: ReturnType<typeof vi.fn>) =>
  fetchMock.mock.calls.filter(([url]) => String(url) === '/api/v1/managed-transmit');
const postCalls = (fetchMock: ReturnType<typeof vi.fn>) =>
  fetchMock.mock.calls.filter(([url]) => String(url) === '/api/v1/managed-transmit/command');

beforeEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  startAudio.mockClear();
  setLocale('en-US');
  invalidateManagedTransmit();
  vi.spyOn(console, 'info').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  invalidateManagedTransmit();
});

describe('stale-press refusal and recovery through the real wiring (MOR-4934 P1-2)', () => {
  it('refuses visibly, recovers with one GET, and keys only on the second press', async () => {
    // The recovery GET stays in flight until the test lets it through, so
    // each step is observable: refusal visible -> one GET -> no replay.
    const recoveryGate: { resolve: ((response: Response) => void) | null } = { resolve: null };
    const fetchMock = vi.fn(async (url: unknown, init?: RequestInit): Promise<Response> => {
      const path = String(url);
      if (path === '/api/v1/managed-transmit' && (init?.method ?? 'GET') === 'GET') {
        return new Promise<Response>((resolve) => {
          recoveryGate.resolve = resolve;
        });
      }
      if (path === '/api/v1/managed-transmit/command' && init?.method === 'POST') {
        return new Response(
          JSON.stringify({ ok: true, operation: 'transmit_on', result: 'accepted' }),
          { status: 202, headers: { 'Content-Type': 'application/json' } },
        );
      }
      throw new Error(`unexpected fetch ${init?.method ?? 'GET'} ${path}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    const freshRecovery = () =>
      new Response(JSON.stringify(rxDocument('2026-11-28T00:00:01.000Z')), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });

    // Seed one fresh RX snapshot before constructing the controller so the
    // surface mounts in the enabled state, then go stale the way the
    // existing refusal tests do: invalidate the store and publish without a
    // transport read (no fetch involved yet).
    receiveManagedTransmitSnapshot(rxDocument('2026-11-28T00:00:00.000Z'));
    const browser = createManagedBrowserDependencies();
    const controller = new ManagedTxController(browser.dependencies);
    const surfaceTarget = document.createElement('div');
    document.body.appendChild(surfaceTarget);
    const surface = mount(RefusalSurface, {
      target: surfaceTarget,
      props: { controller, standard: false },
    });
    const toastTarget = document.createElement('div');
    document.body.appendChild(toastTarget);
    const toast = mount(Toast, { target: toastTarget });
    flushSync();

    const key = surfaceTarget.querySelector('[data-testid="rx-tx-key"]') as HTMLButtonElement;
    const visibleRefusalLine = (): HTMLElement | null =>
      surfaceTarget.querySelector('[data-reason="authority_unavailable"]');
    const renderedToasts = (): string =>
      [...toastTarget.querySelectorAll('.toast-msg')].map((node) => node.textContent ?? '').join('\n');
    try {
      expect(key.disabled).toBe(false);

      // Fresh, then stale behind the surface's back: the store goes stale
      // while the mounted UI still shows the enabled key (the enabled-click
      // race), so the operator's press reaches `transmitOn` on stale
      // authority. No transport read has happened yet.
      invalidateManagedTransmit();
      expect(getCalls(fetchMock)).toHaveLength(0);

      // Stale press on the real UI: the button the operator can still reach.
      key.click();
      await vi.waitFor(() => {
        expect(renderedToasts()).toContain(messageFromReasonCode('txAuthorityUnavailable'));
      });
      flushSync();

      // The refusal is rendered (real Toast) and the fault line is visible.
      expect(visibleRefusalLine()).not.toBeNull();
      expect(visibleRefusalLine()?.textContent)
        .toBe(messageFromReasonCode('txAuthorityUnavailable'));
      // No audio attempt and no command on a refused press.
      expect(startAudio).not.toHaveBeenCalled();
      // Exactly one recovery GET in flight, and no automatic ON replay yet.
      await vi.waitFor(() => expect(getCalls(fetchMock)).toHaveLength(1));
      expect(postCalls(fetchMock)).toHaveLength(0);

      // Let the recovery GET land: the snapshot goes fresh with no replay,
      // and the refusal is superseded.
      recoveryGate.resolve?.(freshRecovery());
      await vi.waitFor(() => expect(controller.snapshot().fresh).toBe(true));
      flushSync();
      expect(postCalls(fetchMock)).toHaveLength(0);
      expect(visibleRefusalLine()).toBeNull();

      // A second UI press now reaches the command API.
      const keyAfterRecovery = surfaceTarget.querySelector(
        '[data-testid="rx-tx-key"]',
      ) as HTMLButtonElement;
      expect(keyAfterRecovery.disabled).toBe(false);
      keyAfterRecovery.click();
      await vi.waitFor(() => expect(postCalls(fetchMock)).toHaveLength(1));
      expect(JSON.parse(postCalls(fetchMock)[0][1]?.body as string)).toEqual({
        operation: 'transmit_on',
      });
      expect(startAudio).toHaveBeenCalledTimes(1);
      // One trailing refresh GET after the accepted command, nothing more.
      await vi.waitFor(() => expect(getCalls(fetchMock)).toHaveLength(2));
      recoveryGate.resolve?.(freshRecovery());
      await vi.waitFor(() => expect(controller.snapshot().fresh).toBe(true));
    } finally {
      await unmount(surface);
      await unmount(toast);
      controller.dispose();
      browser.dispose();
      surfaceTarget.remove();
      toastTarget.remove();
    }
  });
});

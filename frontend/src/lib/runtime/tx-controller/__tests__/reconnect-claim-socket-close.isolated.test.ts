/**
 * MOR-5457 — the retained TX claim through a REAL control-socket close.
 *
 * Unlike the harness tests (which only mark the managed document stale),
 * this stack drives the real `WsChannel` singleton at the socket
 * boundary: closing the socket is what clears the live capability view
 * (`clearCapabilities` in `ws-client`) and fires the session transition
 * the App TX host invalidates on. The owed claim must survive that close
 * — claim-only, with no intent a gesture could route on — while the
 * capability view is provably gone.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';
import type { ManagedTransmitDocument } from '$lib/types/managed-transmit';
import { txClaim } from '../../../../semantic/rx-tx-surface';

vi.mock('$lib/runtime/adapters/tx-adapter', () => ({
  getTxAudioControl: () => ({
    onTxAudioDied: () => () => {},
    startManagedTx: async () => null,
    stopLocalAudio: () => {},
  }),
}));

let sampled = 0;
const document = (input: {
  intent?: 'rx' | 'transmit'; observedPtt?: 'off' | 'on' | 'unknown'; releaseRequired?: boolean;
} = {}): ManagedTransmitDocument => ({
  schemaVersion: 1,
  sampledAt: new Date(Date.UTC(2026, 8, 24, 0, 0, 0, ++sampled)).toISOString(),
  managedTransmit: {
    status: 'available',
    intent: input.intent === 'transmit' ? { kind: 'transmit' } : { kind: 'rx' },
    releaseRequired: input.releaseRequired ?? false,
    lastError: null, lastActuation: null, abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null },
  },
  txObservation: { observedPtt: input.observedPtt ?? 'off' },
});

describe('retained TX claim through a real control-socket close (MOR-5457)', () => {
  let originalWebSocket: typeof WebSocket;
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    instances.length = 0;
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the mock as the global WebSocket constructor
    globalThis.WebSocket = MockWebSocket;
    vi.resetModules();
  });
  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    vi.clearAllTimers();
    vi.useRealTimers();
    vi.resetModules();
  });

  it('keeps the owed claim (claim-only) while the close clears capabilities', async () => {
    const wsClient = await import('$lib/transport/ws-client');
    const capabilities = await import('$lib/stores/capabilities.svelte');
    const managedStore = await import('$lib/stores/managed-transmit.svelte');
    const { createManagedBrowserDependencies } = await import('../browser-dependencies');
    const { ManagedTxController } = await import('../managed-controller');

    managedStore.receiveManagedTransmitSnapshot(
      document({ intent: 'transmit', observedPtt: 'on', releaseRequired: true }),
    );
    const factory = createManagedBrowserDependencies();
    const controller = new ManagedTxController(factory.dependencies);
    // The App host's session wiring, minus its HTTP refresh: a lost
    // session invalidates the cached document synchronously.
    factory.subscribeSession((session) => {
      if (session.state !== 'connected') controller.invalidate();
    });
    expect(controller.snapshot()).toMatchObject({ fresh: true, intent: 'latched', radioTx: 'on' });
    expect(txClaim(controller.snapshot())).toBe('on-air');

    capabilities.setCapabilities({
      stateContractVersion: 1, providerGeneration: 0, tx: true, capabilities: ['tx'],
    } as never);
    expect(capabilities.getCapabilities()).not.toBeNull();

    wsClient.connect('ws://test/api/v1/ws');
    const socket = instances[0];
    socket.simulateOpen();
    // A real close of the control socket: capabilities are cleared by
    // the channel's own state-change handler, and the session loss
    // invalidates the managed document.
    socket.simulateClose();

    expect(capabilities.getCapabilities()).toBeNull();
    const retained = controller.snapshot();
    expect(retained).toMatchObject({
      fresh: false, intent: null, radioTx: 'unknown', txRisk: 'uncertain', releaseRequired: true,
    });
    expect(txClaim(retained)).toBe('owed');

    controller.dispose();
    factory.dispose();
    wsClient.disconnectAll();
  });
});

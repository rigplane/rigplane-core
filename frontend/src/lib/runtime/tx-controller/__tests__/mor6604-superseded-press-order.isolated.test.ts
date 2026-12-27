import { describe, expect, it, vi } from 'vitest';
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

async function flush(steps = 40) {
  for (let i = 0; i < steps; i += 1) await Promise.resolve();
}

function makeDoc(second: number, keyed = false): ManagedTransmitDocument {
  return {
    schemaVersion: 1,
    sampledAt: new Date(Date.UTC(2026, 11, 25, 0, 0, second)).toISOString(),
    managedTransmit: {
      status: 'available',
      intent: keyed ? { kind: 'ptt', owner: 'page' } : { kind: 'rx' },
      releaseRequired: keyed,
      lastError: null,
      notice: null,
      txReadback: 'supported',
      lastActuation: null,
      abortErrors: [],
      tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
    },
    txObservation: { observedPtt: keyed ? 'on' : 'off' },
  };
}

describe('MOR-6604 release reply before superseded press reply', () => {
  it('settles in receive without a notice or stop debt, then keys on the next press', async () => {
    vi.resetModules();
    instances.length = 0;
    vi.stubGlobal('WebSocket', MockWebSocket);
    let document = makeDoc(0);
    const station = vi.fn(async (path: string) => path === '/api/v1/managed-transmit'
      ? new Response(JSON.stringify(document), { status: 200 })
      : new Response(null, { status: 404 }));
    vi.stubGlobal('fetch', station);
    const ws = await import('$lib/transport/ws-client');
    const { setRadioReady } = await import('$lib/stores/connection.svelte');
    const { managedTransmitAppliedRevision } = await import('$lib/stores/managed-transmit.svelte');
    const { ManagedTxController } = await import('../managed-controller');
    const { createManagedBrowserDependencies } = await import('../browser-dependencies');
    const browser = createManagedBrowserDependencies();
    const tx = new ManagedTxController(browser.dependencies);
    const notices: unknown[] = [];
    const off = ws.onMessage((message) => {
      if (message.type === 'notification') notices.push(message);
    });
    try {
      ws.connect('ws://station.test/api/v1/ws');
      const [socket] = instances;
      socket.simulateOpen();
      setRadioReady(true);
      await tx.refresh();
      expect(tx.snapshot().fresh).toBe(true);

      const commands = () => socket.sent
        .map((raw) => JSON.parse(raw) as { type: string; name: string; id: string })
        .filter((frame) => frame.type === 'cmd');
      const reply = (id: string, result: object = {}) => {
        socket.simulateMessage(JSON.stringify({ type: 'response', id, ok: true, result }));
      };

      expect(tx.pttOn()).toBe(true);
      await flush();
      const released = tx.pttOff();
      const [press, release] = commands();
      expect(commands().map(({ name }) => name)).toEqual(['ptt_on', 'ptt_off']);
      reply(release.id);
      await released;
      reply(press.id, { superseded: true });
      await flush();

      const revision = managedTransmitAppliedRevision();
      document = makeDoc(1);
      await tx.refresh();
      expect(managedTransmitAppliedRevision()).toBeGreaterThan(revision);
      expect(notices).toEqual([]);
      expect(tx.snapshot()).toMatchObject({ fresh: true, phase: 'idle', releaseRequired: false });
      expect(txClaim(tx.snapshot())).toBe('none');
      expect(tx.transmissionInPlay()).toBe(false);
      // A second lift with no new press would send ptt_off if a hold stop were owed.
      await tx.pttOff();
      expect(commands().map(({ name }) => name)).toEqual(['ptt_on', 'ptt_off']);

      expect(tx.pttOn()).toBe(true);
      await flush();
      expect(commands().map(({ name }) => name)).toEqual(['ptt_on', 'ptt_off', 'ptt_on']);
      expect(station.mock.calls.every(([path]) => path === '/api/v1/managed-transmit')).toBe(true);
      document = makeDoc(2, true);
      reply(commands()[2].id);
      await flush();
      await tx.refresh();
      expect(txClaim(tx.snapshot())).toBe('on-air');
      expect(notices).toEqual([]);
    } finally {
      off();
      tx.dispose();
      browser.dispose();
      ws.disconnectAll();
      vi.unstubAllGlobals();
    }
  });
});

import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { CommandDeliveryEvent } from '$lib/transport/ws-client';
// MOR-6111 fourth pass: a press made while the radio is away must not key
// after the return. The page captures the provider generation it knows at
// the press, before the microphone opens, and sends it with the request.
// A late request is refused; the microphone closes, the button goes idle,
// and the operator sees the refusal. A second press sends the new
// generation and keys.
const h = vi.hoisted(() => ({
  deliveries: new Set<(event: CommandDeliveryEvent) => void>(),
  sessions: new Set<(event: never) => void>(),
  messages: new Set<(message: { type?: string; name?: string; data?: unknown }) => void>(),
  sessionState: 'disconnected' as 'disconnected' | 'connected',
  appliedRevision: 0,
  notify: vi.fn(),
  send: vi.fn((_name: string, _params: Record<string, unknown>, _id?: string): boolean => true),
  start: vi.fn(async (): Promise<string | null> => null), stop: vi.fn(),
  submit: vi.fn(async (
    _operation?: 'transmit_on' | 'force_off', _providerGeneration?: number | null,
  ) => 'accepted' as const),
  setTot: vi.fn(async () => {}), ids: 0, stale: true, remainingMs: null as number | null,
  refresh: vi.fn(async () => {}),
  generation: 3 as number | null,
}));
vi.mock('$lib/stores/managed-transmit.svelte', () => ({
  managedTransmitSnapshot: () => null, managedTransmitIsStale: () => h.stale,
  managedTransmitRemainingMs: () => h.remainingMs, refreshManagedTransmit: h.refresh,
  invalidateManagedTransmit: vi.fn(), submitManagedTransmit: h.submit,
  setManagedTransmitTot: h.setTot, managedTransmitAppliedRevision: () => h.appliedRevision,
}));
vi.mock('$lib/types/protocol', () => ({ makeCommandId: () => `cmd-${++h.ids}` }));
vi.mock('$lib/runtime/adapters/tx-adapter', () => ({ getTxAudioControl: () => ({
  onTxAudioDied: () => () => {},
  startManagedTx: h.start, stopLocalAudio: h.stop,
}) }));
vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: h.send,
  emitLocalNotification: h.notify,
  onCommandDelivery: (fn: (event: CommandDeliveryEvent) => void) => {
    h.deliveries.add(fn); return () => h.deliveries.delete(fn);
  },
  onControlSessionTransition: (fn: (event: never) => void) => {
    h.sessions.add(fn); return () => h.sessions.delete(fn);
  },
  onMessage: (fn: (message: { type?: string; name?: string; data?: unknown }) => void) => {
    h.messages.add(fn); return () => h.messages.delete(fn);
  },
  getControlSession: () => ({ state: h.sessionState, epoch: 4 }),
}));
import { createManagedBrowserDependencies } from '../browser-dependencies';
import { ManagedTxController } from '../managed-controller';
import { ManagedTransmitError } from '$lib/transport/managed-transmit-client';
const emit = (event: CommandDeliveryEvent) => [...h.deliveries].forEach((fn) => fn(event));
const freshIdle = (controller: ManagedTxController) => ({
  ...controller.snapshot(), fresh: true,
});
const setup = () => {
  const browser = createManagedBrowserDependencies();
  const dependencies = {
    ...browser.dependencies, pressProviderGeneration: () => h.generation,
  };
  const controller = new ManagedTxController(dependencies);
  return { browser, controller, dependencies };
};
beforeEach(() => {
  h.deliveries.clear(); h.sessions.clear(); h.messages.clear();
  h.sessionState = 'disconnected'; h.appliedRevision = 0;
  h.send.mockReset().mockReturnValue(true);
  h.start.mockClear(); h.stop.mockClear(); h.submit.mockClear(); h.ids = 0;
  h.notify.mockClear(); h.setTot.mockClear(); h.stale = true; h.remainingMs = null;
  h.refresh.mockClear(); h.generation = 3;
});
describe('press-time provider generation (MOR-6111)', () => {
  it('hold: a slow microphone that opens after the return sends the press generation', async () => {
    let openMicrophone!: (value: string | null) => void;
    h.start.mockImplementationOnce(() => new Promise<string | null>((resolve) => {
      openMicrophone = resolve;
    }));
    const { browser, controller } = setup();
    try {
      controller.pttOn();
      await vi.waitFor(() => expect(h.start).toHaveBeenCalledOnce());
      // The radio returns while the microphone is still opening.
      h.generation = 4;
      // The microphone opens late; the request carries the press generation.
      openMicrophone(null);
      await vi.waitFor(() => {
        expect(h.send).toHaveBeenCalledExactlyOnceWith('ptt_on', { providerGeneration: 3 }, 'cmd-1');
      });
      emit({ commandId: 'cmd-1', kind: 'response-error', originalEpoch: 4, eventEpoch: 4 });
      await vi.waitFor(() => expect(h.stop).toHaveBeenCalledOnce());
      expect(controller.snapshot().phase).toBe('idle');
      expect(h.notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), 'txStartRefused');

      // A second press sends the new generation and keys.
      h.stop.mockClear(); h.notify.mockClear();
      controller.pttOn();
      await vi.waitFor(() => {
        expect(h.send).toHaveBeenCalledWith('ptt_on', { providerGeneration: 4 }, 'cmd-2');
      });
      emit({ commandId: 'cmd-2', kind: 'response-ok', originalEpoch: 4, eventEpoch: 4 });
      await Promise.resolve();
      // The accepted path never stops the audio nor notifies.
      expect(h.stop).not.toHaveBeenCalled();
      expect(h.notify).not.toHaveBeenCalled();
    } finally { controller.dispose(); browser.dispose(); }
  });

  it('latch: a slow microphone that opens after the return sends the press generation', async () => {
    let openMicrophone!: (value: string | null) => void;
    h.start.mockImplementationOnce(() => new Promise<string | null>((resolve) => {
      openMicrophone = resolve;
    }));
    const { browser, controller, dependencies } = setup();
    const snapshot = vi.spyOn(dependencies, 'snapshot')
      .mockImplementation(() => freshIdle(controller));
    try {
      controller.transmitOn();
      await vi.waitFor(() => expect(h.start).toHaveBeenCalledOnce());
      h.generation = 5;
      h.submit.mockRejectedValueOnce(new ManagedTransmitError('authority_unavailable', 409, 'authority_unavailable'));
      openMicrophone(null);
      await vi.waitFor(() => {
        expect(h.submit).toHaveBeenCalledExactlyOnceWith('transmit_on', 3);
      });
      await vi.waitFor(() => expect(h.stop).toHaveBeenCalledOnce());
      expect(controller.snapshot().phase).toBe('idle');
      expect(h.notify).toHaveBeenCalledExactlyOnceWith('error', expect.any(String), 'txAuthorityUnavailable');

      h.stop.mockClear(); h.notify.mockClear();
      h.submit.mockResolvedValueOnce('accepted');
      controller.transmitOn();
      await vi.waitFor(() => {
        expect(h.submit).toHaveBeenCalledWith('transmit_on', 5);
      });
      expect(h.stop).not.toHaveBeenCalled();
      expect(h.notify).not.toHaveBeenCalled();
    } finally { snapshot.mockRestore(); controller.dispose(); browser.dispose(); }
  });

  it('a press on a connected radio with no generation change still keys', async () => {
    let openMicrophone!: (value: string | null) => void;
    h.start.mockImplementationOnce(() => new Promise<string | null>((resolve) => {
      openMicrophone = resolve;
    }));
    const { browser, controller } = setup();
    try {
      controller.pttOn();
      await vi.waitFor(() => expect(h.start).toHaveBeenCalledOnce());
      openMicrophone(null);
      await vi.waitFor(() => {
        expect(h.send).toHaveBeenCalledExactlyOnceWith('ptt_on', { providerGeneration: 3 }, 'cmd-1');
      });
      emit({ commandId: 'cmd-1', kind: 'response-ok', originalEpoch: 4, eventEpoch: 4 });
      await vi.waitFor(() => expect(h.send).toHaveBeenCalledTimes(1));
      await Promise.resolve();
      expect(h.stop).not.toHaveBeenCalled();
      expect(h.notify).not.toHaveBeenCalled();
    } finally { controller.dispose(); browser.dispose(); }
  });

  it('releases never carry a generation', async () => {
    const { browser, controller, dependencies } = setup();
    const snapshot = vi.spyOn(dependencies, 'snapshot')
      .mockImplementation(() => freshIdle(controller));
    try {
      controller.pttOn();
      await vi.waitFor(() => {
        expect(h.send).toHaveBeenCalledExactlyOnceWith('ptt_on', { providerGeneration: 3 }, 'cmd-1');
      });
      emit({ commandId: 'cmd-1', kind: 'response-ok', originalEpoch: 4, eventEpoch: 4 });
      const off = controller.pttOff();
      await vi.waitFor(() => {
        expect(h.send).toHaveBeenCalledWith('ptt_off', {}, 'cmd-2');
      });
      emit({ commandId: 'cmd-2', kind: 'response-ok', originalEpoch: 4, eventEpoch: 4 });
      await off;
      expect(h.send).toHaveBeenCalledWith('ptt_on', { providerGeneration: 3 }, 'cmd-1');
      expect(h.send).toHaveBeenCalledWith('ptt_off', {}, 'cmd-2');

      controller.transmitOn();
      await vi.waitFor(() => {
        expect(h.submit).toHaveBeenCalledWith('transmit_on', 3);
      });
      await controller.forceOff();
      expect(h.submit).toHaveBeenCalledWith('force_off');
      expect(h.submit.mock.calls.filter(([operation]) => operation === 'force_off').every((call) => call.length === 1)).toBe(true);
    } finally { snapshot.mockRestore(); controller.dispose(); browser.dispose(); }
  });

  it('a hold blocked in the page notifies exactly once, with the true cause', async () => {
    // The real sendCommand refuses while the session is live and the radio
    // link is degraded, and tells the operator itself; emulate that half of
    // its contract (warn, then refuse) at the seam.
    h.sessionState = 'connected';
    h.send.mockImplementationOnce(() => {
      h.notify('warning', 'Command not sent — link to the radio is degraded', 'commandRefusedLinkDegraded');
      return false;
    });
    const { browser, controller } = setup();
    try {
      controller.pttOn();
      await vi.waitFor(() => {
        expect(h.send).toHaveBeenCalledExactlyOnceWith('ptt_on', { providerGeneration: 3 }, 'cmd-1');
      });
      await vi.waitFor(() => expect(h.stop).toHaveBeenCalledOnce());
      expect(controller.snapshot().phase).toBe('idle');
      // Exactly the page's own warning — the controller's generic latch
      // refusal for the same hold must not add a second notice.
      expect(h.notify).toHaveBeenCalledExactlyOnceWith(
        'warning', 'Command not sent — link to the radio is degraded', 'commandRefusedLinkDegraded',
      );
    } finally { controller.dispose(); browser.dispose(); }
  });

  it('a hold refused by the server for an old generation notifies exactly once, with the refusal', async () => {
    h.sessionState = 'connected';
    const { browser, controller } = setup();
    try {
      controller.pttOn();
      await vi.waitFor(() => {
        expect(h.send).toHaveBeenCalledExactlyOnceWith('ptt_on', { providerGeneration: 3 }, 'cmd-1');
      });
      // The radio returns while the request is in flight; the server
      // refuses the stale generation.
      h.generation = 4;
      emit({ commandId: 'cmd-1', kind: 'response-error', originalEpoch: 4, eventEpoch: 4 });
      await vi.waitFor(() => expect(h.stop).toHaveBeenCalledOnce());
      expect(controller.snapshot().phase).toBe('idle');
      // Exactly one notice, and it reports the refusal — not a link problem.
      expect(h.notify).toHaveBeenCalledTimes(1);
      expect(h.notify).toHaveBeenCalledWith('error', expect.any(String), 'txStartRefused');
      expect(h.notify).not.toHaveBeenCalledWith('warning', expect.anything(), expect.anything());
    } finally { controller.dispose(); browser.dispose(); }
  });
});

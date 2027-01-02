/**
 * MOR-7247 — NB/NR/AGC show what the radio really did.
 *
 * Vertical slice through the real chain (radio-intents -> ws-client ->
 * fake socket -> commands store -> panel-adapters), with only the WebSocket,
 * the capabilities HTTP fetch and the clock replaced. Covers the advertised
 * wait (observation never ends it, the terminal event does), the per-outcome
 * phases and text keys, admission, receiver independence, the silent guard,
 * disconnect forgetting the advertisement, the untouched 3 s grace without an
 * advertisement, and the operator toast texts.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Capabilities } from '../../../types/capabilities';
import { MockWebSocket, instances } from '../../../transport/__tests__/support/fake-ws-backend';

const fetchCapabilities = vi.hoisted(() => vi.fn());
vi.mock('../../../transport/http-client', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../../transport/http-client')>(), fetchCapabilities }));

function makeCapabilities(): Capabilities {
  return {
    model: 'TEST', scope: false, audio: false, tx: false, capabilities: [],
    receivers: 1, vfoScheme: 'single', freqRanges: [], modes: [],
    filters: [],
    audioConfig: { sampleRate: 48_000, channels: 1, codecs: [] },
    webrtc: { available: false, enabled: false }, txBands: null,
    stateContractVersion: 1, providerGeneration: 0,
  };
}

const observed = (at: number) => ({
  storePath: 'x', observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: at,
});

function snapshot(nb: boolean, at: number, revision: number, withNbMarker: boolean) {
  const fieldStatus: Record<string, unknown> = withNbMarker ? { 'main.nb': observed(at) } : {};
  return {
    revision, stateRevision: revision, freshnessRevision: 1, healthRevision: 1, observationSeq: at,
    updatedAt: '2026-06-03T00:00:00Z', active: 'MAIN', ptt: false, split: false, dualWatch: false,
    tunerStatus: 0, stateContractVersion: 1, providerGeneration: 0,
    txTarget: { status: 'unknown', reason: 'not-observed' },
    connection: { rigConnected: true, radioReady: true, controlConnected: true },
    main: {
      freqHz: 14_074_000, mode: 'USB', filter: 1, dataMode: 0, sMeter: 0, att: 0, preamp: 0,
      nb, nr: false, afLevel: 128, rfGain: 128, squelch: 0, agc: 1,
    },
    fieldStatus,
  };
}
type Snapshot = ReturnType<typeof snapshot>;

function envelope(state: Snapshot, kind: 'full' | 'delta') {
  return {
    type: kind,
    ...(kind === 'full' ? { data: state } : { changed: { main: state.main, fieldStatus: state.fieldStatus }, removed: [] }),
    revision: state.revision, stateRevision: state.stateRevision, freshnessRevision: 1,
    healthRevision: 1, observationSeq: state.observationSeq, stateContractVersion: 1, providerGeneration: 0,
  };
}

const accepted = (id: string) => ({ type: 'response', id, ok: true, result: {} });
const reconciled = (commandId: string, seq: number) => ({
  type: 'command_lifecycle', commandId, state: 'reconciled', source: 'websocket',
  target: 'receiver.main.operator_toggles.nb', timestampMonotonic: seq + 0.5,
  message: 'confirmed by matching observation', details: { revision: 2, observationSeq: seq },
});
const failedOutcome = (commandId: string, outcome: string) => ({
  type: 'command_lifecycle', commandId, state: 'failed',
  message: 'read-back decided', details: { outcome },
});
const timedOutOutcome = (commandId: string, outcome: string) => ({
  type: 'command_lifecycle', commandId, state: 'timed_out',
  message: 'read-back decided', details: { outcome },
});

const cleanups: Array<() => void> = [];

async function boot(advertised: string[] | null) {
  const ws = await import('../../../transport/ws-client');
  const radio = await import('../../../stores/radio.svelte');
  const capabilities = await import('../../../stores/capabilities.svelte');
  const store = await import('../../../stores/commands.svelte');
  const intents = await import('../../commands/radio-intents');
  const panel = await import('../panel-adapters');
  cleanups.push(() => ws.disconnect());
  capabilities.setCapabilities(makeCapabilities());
  ws.connect('ws://test/api/v1/ws');
  const socket = instances[0];
  socket.simulateOpen();
  const send = (frame: object) => socket.simulateMessage(JSON.stringify(frame));
  if (advertised !== null) {
    send({
      type: 'hello', proto: 1, server: 'test', version: 'x', radio: 'TEST',
      connected: true, capabilities: [], commandOutcomes: advertised,
    });
  }
  send({ type: 'state_update', data: envelope(snapshot(false, 10, 1, true), 'full') });
  expect(radio.getRadioState()?.main.nb, 'the seed state was accepted').toBe(false);
  const sentCommands = () => socket.sent
    .map((frame) => JSON.parse(frame) as { type: string; id?: string })
    .filter((frame) => frame.type === 'cmd');
  return {
    socket, reply: send,
    pushNb: (nb: boolean, at: number) =>
      send({ type: 'state_update', data: envelope(snapshot(nb, at, 2, true), 'delta') }),
    dispatchNb: (on: boolean, receiver: 0 | 1 = 0) =>
      intents.dispatchRadioIntentWithResult({ name: 'set_nb', params: { on, receiver } }),
    dispatchNr: (on: boolean, receiver: 0 | 1 = 0) =>
      intents.dispatchRadioIntentWithResult({ name: 'set_nr', params: { on, receiver } }),
    dispatchAgc: (mode: number, receiver: 0 | 1 = 0) =>
      intents.dispatchRadioIntentWithResult({ name: 'set_agc', params: { mode, receiver } }),
    record: (id: string, epoch: number) => store.getCommandLifecycle(id, epoch)!,
    advertised: (name: string) => ws.getControlSession().commandOutcomes?.includes(name) ?? false,
    agcArmed: () => panel.getAgcArmed(),
    pendingNb: (receiver: 0 | 1 = 0) => panel.getPendingNbOn(receiver),
    view: (control: 'nb' | 'nr' | 'agc', receiver: 0 | 1 | null) =>
      panel.getControlOutcomeView(control, receiver),
    confirmedNb: () => radio.getRadioState()?.main.nb ?? null,
    sentCommands,
    onMessage: ws.onMessage,
    replaceRadio: () => send({ type: 'state_update', data: {
      ...envelope({ ...snapshot(false, 1, 1, true), providerGeneration: 1 }, 'full'), providerGeneration: 1 } }),
  };
}

describe('MOR-7247 command outcomes', () => {
  let originalWebSocket: typeof WebSocket;

  beforeEach(() => {
    instances.length = 0;
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the mock as the global WebSocket constructor
    globalThis.WebSocket = MockWebSocket;
    vi.resetModules();
    vi.useFakeTimers();
    fetchCapabilities.mockResolvedValue(makeCapabilities());
  });

  afterEach(() => {
    for (const cleanup of cleanups.splice(0)) cleanup();
    vi.clearAllTimers();
    vi.useRealTimers();
    globalThis.WebSocket = originalWebSocket;
    vi.resetModules();
  });

  it('sends nothing when the same value is already waiting, and supersedes on a different value', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const first = h.dispatchNb(true);
    expect(first.transportAccepted).toBe(true);
    h.reply(accepted(first.lifecycle.id));
    const second = h.dispatchNb(true);
    expect(second.lifecycle.id).toBe(first.lifecycle.id);
    expect(second.transportAccepted, 'the request is already on its way').toBe(true);
    expect(h.sentCommands(), 'one command on the wire for two identical dispatches').toHaveLength(1);
    const third = h.dispatchNb(false);
    expect(h.sentCommands()).toHaveLength(2);
    expect(third.lifecycle.id).not.toBe(first.lifecycle.id);
  });

  it('keeps MAIN and SUB independent for the same value', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const main = h.dispatchNb(true, 0);
    const sub = h.dispatchNb(true, 1);
    expect(sub.lifecycle.id).not.toBe(main.lifecycle.id);
    expect(h.sentCommands()).toHaveLength(2);
    expect(h.view('nb', 0)?.phase).toBe('pending');
    expect(h.view('nb', 1)?.phase).toBe('pending');
  });

  it('keeps an advertised wait through field observations and ends it on reconciliation', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const sent = h.dispatchNb(true);
    h.reply(accepted(sent.lifecycle.id));
    h.pushNb(false, 11);
    expect(h.pendingNb(), 'old-value observation after the ack keeps the wait').toBe(true);
    expect(h.view('nb', 0)).toMatchObject({ phase: 'pending', requested: true, commandId: sent.lifecycle.id });
    expect(h.confirmedNb(), 'selection never follows the wanted value').toBe(false);
    h.pushNb(true, 12);
    expect(h.pendingNb(), 'even the wanted observation does not end an advertised wait').toBe(true);
    h.reply(reconciled(sent.lifecycle.id, 12));
    expect(h.record(sent.lifecycle.id, sent.lifecycle.originalEpoch).status).toBe('confirmed');
    expect(h.pendingNb()).toBeNull();
    expect(h.view('nb', 0)).toMatchObject({ phase: 'idle', requested: null, textKey: null });
  });

  it('maps not-applied, refused and no-answer to their phase and text key, pressed state unchanged', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const refused = h.dispatchNr(true);
    h.reply(accepted(refused.lifecycle.id));
    h.reply(failedOutcome(refused.lifecycle.id, 'refused'));
    expect(h.view('nr', 0)).toMatchObject({
      phase: 'refused', requested: true, textKey: 'core.toast.commandRefused', commandId: refused.lifecycle.id,
    });
    const notApplied = h.dispatchNb(true);
    h.reply(accepted(notApplied.lifecycle.id));
    h.reply(failedOutcome(notApplied.lifecycle.id, 'not_applied'));
    expect(h.view('nb', 0)).toMatchObject({
      phase: 'not-applied', requested: true, textKey: 'core.toast.commandNotApplied',
    });
    expect(h.confirmedNb(), 'a failure never moves the confirmed reading').toBe(false);
    const noAnswer = h.dispatchAgc(2);
    h.reply(accepted(noAnswer.lifecycle.id));
    h.reply(timedOutOutcome(noAnswer.lifecycle.id, 'no_answer'));
    expect(h.view('agc', 0)).toMatchObject({
      phase: 'no-answer', requested: 2, textKey: 'core.toast.commandNoAnswer',
    });
  });

  it('ends unverifiable and the silent guard with no phase', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const silent = h.dispatchNb(true);
    h.reply(accepted(silent.lifecycle.id));
    h.reply(timedOutOutcome(silent.lifecycle.id, 'unverifiable'));
    expect(h.record(silent.lifecycle.id, silent.lifecycle.originalEpoch).status).toBe('timed-out');
    expect(h.view('nb', 0)).toMatchObject({ phase: 'idle', requested: null, textKey: null });
    const guarded = h.dispatchNr(true);
    h.reply(accepted(guarded.lifecycle.id));
    vi.advanceTimersByTime(14_999);
    expect(h.record(guarded.lifecycle.id, guarded.lifecycle.originalEpoch).status).toBe('acknowledged');
    vi.advanceTimersByTime(1);
    expect(h.record(guarded.lifecycle.id, guarded.lifecycle.originalEpoch).status).toBe('timed-out');
    expect(h.view('nr', 0)).toMatchObject({ phase: 'idle', requested: null, textKey: null });
  });

  it('retains a failure for the bounded window, then retires it; a later view sees the same result', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const sent = h.dispatchNb(true);
    h.reply(accepted(sent.lifecycle.id));
    h.reply(failedOutcome(sent.lifecycle.id, 'not_applied'));
    expect(h.view('nb', 0)).toMatchObject({ phase: 'not-applied' });
    expect(h.view('nb', 0)).toEqual(h.view('nb', 0));
    vi.advanceTimersByTime(5_000);
    expect(h.record(sent.lifecycle.id, sent.lifecycle.originalEpoch)).toBeUndefined();
    expect(h.view('nb', 0)).toMatchObject({ phase: 'idle' });
  });

  it('returns null when the receiver is unknown and forgets the advertisement on disconnect', async () => {
    const h = await boot(['set_nb']);
    expect(h.advertised('set_nb')).toBe(true);
    expect(h.view('nb', null)).toBeNull();
    h.socket.simulateClose();
    expect(h.advertised('set_nb')).toBe(false);
  });

  it('accepts a confirmation that overtakes the command response', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const sent = h.dispatchNb(true);
    h.reply(reconciled(sent.lifecycle.id, 12));
    expect(h.view('nb', 0)?.phase).toBe('idle');
    h.reply(accepted(sent.lifecycle.id));
    expect(h.record(sent.lifecycle.id, sent.lifecycle.originalEpoch).status).toBe('confirmed');
    h.dispatchNb(true);
    expect(h.sentCommands(), 'the next press is sent').toHaveLength(2);
  });

  it('ends a command the server replaced on arrival', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const sent = h.dispatchNb(true);
    h.reply({ type: 'response', id: sent.lifecycle.id, ok: true, result: { superseded: true } });
    expect(h.view('nb', 0)?.phase).toBe('idle');
    h.dispatchNb(true);
    expect(h.sentCommands()).toHaveLength(2);
  });

  it('a replaced radio inherits neither the wait nor the failure of the previous one', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const nb = h.dispatchNb(true);
    h.reply(accepted(nb.lifecycle.id));
    const nr = h.dispatchNr(true);
    h.reply(accepted(nr.lifecycle.id));
    h.reply(failedOutcome(nr.lifecycle.id, 'refused'));
    expect(h.view('nr', 0)?.phase).toBe('refused');
    h.replaceRadio();
    expect(h.view('nb', 0)?.phase).toBe('idle');
    expect(h.pendingNb()).toBeNull();
    expect(h.view('nr', 0)?.phase).toBe('idle');
    h.dispatchNb(true);
    expect(h.sentCommands(), 'the press reaches the new radio').toHaveLength(3);
  });

  it('shows the outcome text without the English cause', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const shown: unknown[] = [];
    h.onMessage((message) => { if (message.type === 'notification') shown.push((message as { params?: unknown }).params); });
    const note = { type: 'notification', level: 'error', message: 'x', code: 'commandExecutionFailed', category: 'command' };
    h.reply({ ...note, params: { reason: 'the radio refused the setting', outcome: 'refused', control: 'nb', receiver: 0 } });
    h.reply({ ...note, params: { reason: 'boom' } });
    expect(shown).toEqual([{ outcome: 'refused', control: 'nb', receiver: 0 }, { reason: 'boom' }]);
  });

  it('keeps the AGC wait through an old reading too', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const sent = h.dispatchAgc(2);
    h.reply(accepted(sent.lifecycle.id));
    h.pushNb(false, 11);
    vi.advanceTimersByTime(4_000);
    expect(h.agcArmed()).toMatchObject({ armed: true, value: 2 });
    expect(h.view('agc', 0)).toMatchObject({ phase: 'pending', requested: 2 });
  });

  it('shows a command held during transmit as queued and waits 15 s from the last notice', async () => {
    const h = await boot(['set_nb', 'set_nr', 'set_agc']);
    const sent = h.dispatchNb(true);
    h.reply(accepted(sent.lifecycle.id));
    vi.advanceTimersByTime(3_000);
    // A server clock reading far from the page's own.
    h.reply({
      type: 'command_lifecycle', commandId: sent.lifecycle.id, state: 'queued',
      details: { heldBy: 'tx_interlock', reason: 'tx_active', expiresAt: 12.5 },
    });
    expect(h.view('nb', 0)).toMatchObject({ phase: 'queued', requested: true });
    vi.advanceTimersByTime(14_999);
    expect(h.view('nb', 0)?.phase).toBe('queued');
    vi.advanceTimersByTime(1);
    expect(h.view('nb', 0)?.phase).toBe('idle');
  });

  it('without an advertisement a server confirmation changes nothing and the view follows the old wait', async () => {
    const h = await boot(null);
    const sent = h.dispatchNb(true);
    h.reply(accepted(sent.lifecycle.id));
    h.reply(reconciled(sent.lifecycle.id, 12));
    expect(h.record(sent.lifecycle.id, sent.lifecycle.originalEpoch).status).toBe('acknowledged');
    expect(h.view('nb', 0)?.phase).toBe('pending');
    vi.advanceTimersByTime(3_001);
    expect(h.view('nb', 0)?.phase).toBe('idle');
  });

  it('keeps the 3 s grace for a command without an advertisement', async () => {
    const h = await boot(null);
    const sent = h.dispatchNb(true);
    h.reply(accepted(sent.lifecycle.id));
    expect(h.record(sent.lifecycle.id, sent.lifecycle.originalEpoch).advertised ?? false).toBe(false);
    vi.advanceTimersByTime(2_999);
    expect(h.pendingNb(), 'still waiting inside the grace').toBe(true);
    vi.advanceTimersByTime(2);
    expect(h.pendingNb(), 'grace expiry ends the wait').toBeNull();
  });

  it('tells the operator the outcome in plain words, and keeps the old text otherwise', async () => {
    const { messageFromReasonCode, setLocale } = await import('../../../i18n/index');
    setLocale('en-US');
    expect(messageFromReasonCode('commandExecutionFailed', { outcome: 'not_applied', control: 'nb', reason: 'x' }))
      .toBe('NB was not applied by the radio.');
    expect(messageFromReasonCode('commandExecutionFailed', { outcome: 'refused', control: 'nr', reason: 'x' }))
      .toBe('The radio refused NR.');
    expect(messageFromReasonCode('commandExecutionFailed', { outcome: 'no_answer', control: 'agc', reason: 'x' }))
      .toBe('No answer from the radio about AGC.');
    expect(messageFromReasonCode('commandExecutionFailed', { outcome: 'bogus', control: 'nb', reason: 'boom' }))
      .toBe('Command failed: boom');
    expect(messageFromReasonCode('commandExecutionFailed', { reason: 'boom' }))
      .toBe('Command failed: boom');
    setLocale('ru-RU');
    expect(messageFromReasonCode('commandExecutionFailed', { outcome: 'not_applied', control: 'nb', reason: 'x' }))
      .toBe('Радио не применило NB.');
    setLocale('ja-JP');
    expect(messageFromReasonCode('commandExecutionFailed', { outcome: 'refused', control: 'nr', reason: 'x' }))
      .toBe('無線機はNRを拒否しました。');
    setLocale('en-US');
  });
});

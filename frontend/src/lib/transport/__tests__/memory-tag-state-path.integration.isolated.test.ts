import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { validateCapabilities } from '../../types/capabilities';
import type { MemoryChannelTag, ServerState } from '../../types/state';
import { MockWebSocket, instances } from './support/fake-ws-backend';
import goldenFile from './fixtures/state-wire-goldens.json';

const fetchCapabilities = vi.hoisted(() => vi.fn());
vi.mock('../http-client', async (importOriginal) => ({
  ...await importOriginal<typeof import('../http-client')>(), fetchCapabilities }));

// ─── MOR-5759 review: the memory tag follows the REAL state path ───────────
//
// The other memory-tag tests inject a finished view model or stub the props
// mapper, so they all pass if the browser drops the tuning leaves during a
// live state update. This file drives the producer's own output
// (`state-wire-goldens.json`, written by `scripts/gen_state_wire_goldens.py`
// from the Python encoders — the FTX-1 `allObserved` case is memory mode,
// channel 1 "TEST RPT") through the real WebSocket client, its leaf-delta
// applier and the real radio store, then reads the tag back through the one
// shared derivation and the view model. A later leaf delta in the producer's
// format carries the radio back to VFO mode, the way `yaesu_cat/radio.py`
// reports it: all three leaves at once. Isolated like
// `view-model-memo-delta.integration.isolated.test.ts`.

type Envelope = Record<string, unknown>;
type MemoryTuning = Pick<ServerState, 'tuningSource' | 'memoryChannel' | 'memoryChannelName'>;
interface GoldenEntry { allObserved?: Envelope; capabilities?: Record<string, unknown>; }
const goldens = goldenFile as unknown as Record<string, GoldenEntry>;

let loadedWsClient: typeof import('../ws-client') | null = null;
let originalWebSocket: typeof WebSocket;

beforeEach(() => {
  instances.length = 0;
  originalWebSocket = globalThis.WebSocket;
  // @ts-expect-error install the mock as the global WebSocket constructor
  globalThis.WebSocket = MockWebSocket;
  vi.resetModules();
});

afterEach(() => {
  loadedWsClient?.disconnect();
  loadedWsClient = null;
  globalThis.WebSocket = originalWebSocket;
  vi.resetModules();
});

/** A later leaf delta in the producer's format (`StateUpdateEnvelope`, deltaVersion 2). */
function tuningDelta(previous: Envelope, tuning: MemoryTuning): Envelope {
  const revision = (previous.revision as number) + 1;
  return {
    type: 'delta', deltaVersion: 2,
    stateContractVersion: previous.stateContractVersion,
    providerGeneration: previous.providerGeneration,
    freshnessRevision: revision,
    revision, stateRevision: revision,
    observationSeq: (previous.observationSeq as number) + 1,
    transportSeq: (previous.transportSeq as number) + 1,
    set: [
      [['tuningSource'], tuning.tuningSource],
      [['memoryChannel'], tuning.memoryChannel],
      [['memoryChannelName'], tuning.memoryChannelName],
      [['revision'], revision],
      [['stateRevision'], revision],
      [['observationSeq'], (previous.observationSeq as number) + 1],
      [['updatedAt'], `2026-12-17T12:00:0${revision % 10}+00:00`],
      [['publicStateSeq'], (previous.publicStateSeq as number | undefined ?? 1) + 1],
    ],
  };
}

describe('the memory tag through the real state path (MOR-5759)', () => {
  it('FTX-1: the memory snapshot yields the tag, the VFO-mode delta removes it, a recall brings it back', async () => {
    const entry = goldens['FTX-1'];
    const snapshot = structuredClone(entry.allObserved!);
    expect(snapshot.data).toMatchObject({ tuningSource: 'memory', memoryChannel: 1, memoryChannelName: 'TEST RPT' });
    const caps = validateCapabilities(structuredClone(entry.capabilities!));
    fetchCapabilities.mockResolvedValue(caps);
    const wsClient = await import('../ws-client');
    loadedWsClient = wsClient;
    const store = await import('../../stores/radio.svelte');
    const capabilities = await import('../../stores/capabilities.svelte');
    const { toRadioViewModel } = await import('../../runtime/adapters/radio-view-model-adapter');
    const { memoryChannelTag, toVfoProps } = await import('../../runtime/props/panel-props');
    expect(capabilities.setCapabilities(caps)).toBe(true);
    wsClient.connect('ws://test/api/v1/ws');
    instances[0].simulateOpen();
    const deliver = (data: Envelope) => instances[0].simulateMessage(
      JSON.stringify({ type: 'state_update', data }));
    const state = () => store.getRadioState();
    const fromStore = () => memoryChannelTag(state());
    const fromMainVfo = () => toVfoProps(state(), 'main').memoryTag ?? null;
    const fromViewModel = () => {
      const view = toRadioViewModel(state(), capabilities.getCapabilities());
      return view !== null && Object.hasOwn(view, 'memoryTag') ? view.memoryTag : null;
    };
    const everywhere = () => [fromStore(), fromMainVfo(), fromViewModel()];

    // MOR-5853: every reader gets the same tag, short forms included.
    const tagOf = (channel: number, name: string): MemoryChannelTag => ({
      channel, name, text: `MEM ${channel} · ${name}`,
      forms: [`MEM ${channel} · ${name}`, `MEM ${channel}`, `M${channel}`],
    });

    // Memory mode: the producer's snapshot reaches every reader as the tag.
    deliver(snapshot);
    expect(state()?.tuningSource).toBe('memory');
    expect(everywhere()).toEqual(Array(3).fill(tagOf(1, 'TEST RPT')));
    expect(toVfoProps(state(), 'sub').memoryTag).toBeUndefined();

    // The radio returns to VFO mode: one leaf delta, all three leaves.
    deliver(tuningDelta(snapshot, { tuningSource: 'vfo', memoryChannel: null, memoryChannelName: null }));
    expect(state()?.tuningSource).toBe('vfo');
    expect(state()?.memoryChannel).toBeNull();
    expect(everywhere()).toEqual([null, null, null]);

    // A recall: the tag follows the next leaf delta back.
    const afterVfo = { ...snapshot, revision: 90, observationSeq: 90, transportSeq: 2, publicStateSeq: 2 };
    deliver(tuningDelta(afterVfo, { tuningSource: 'memory', memoryChannel: 25, memoryChannelName: 'Cape Coral' }));
    expect(everywhere()).toEqual(Array(3).fill(tagOf(25, 'Cape Coral')));
  });
});

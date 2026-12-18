/**
 * MOR-5759 review, MOR-5853 — the memory tag follows the REAL state path, on
 * frames the producer made.
 *
 * Producer: `tests/test_memory_recall.py::test_ftx1_reported_tuning_state_reaches_a_websocket_client`.
 * Only the FTX-1's serial wire is faked there; the production web startup,
 * the CAT slow-lane poll, the state store and the server's own delta encoder
 * serve a `?state_delta=2` WebSocket client what is committed in
 * `fixtures/ftx1-memory-tuning-wire.json` (that test rewrites it under
 * `UPDATE_GOLDENS=1` and compares it on every run; its clock-derived leaves
 * are pinned, and the order a delta lists its paths in is sorted):
 *
 *  - `capabilities`: the body `GET /api/v1/capabilities` served — the same
 *    server, so the same provider generation (1) as the frames;
 *  - `frames`: the first client's full state (`publicStateSeq` 1, the tuning
 *    leaves unread), the polled VFO mode, the recall of channel 25 "TEST RPT"
 *    (`publicStateSeq` 3), two live-metadata deltas, and the VFO select back
 *    to VFO (`publicStateSeq` 6);
 *  - `lateJoin`: the full state a client gets when it connects later — the
 *    radio in memory mode again, `publicStateSeq` 10.
 *
 * No envelope is spelled out here. This file replays the frames through the
 * real WebSocket client, its leaf-delta applier and the real radio store,
 * then reads the tag back through the one shared derivation, the REAL props
 * mapper and the view model, and mounts the faces that draw it — the
 * `MobileRadioLayout` in both orientations and the Standard `VfoSurface`
 * tray — with no `toVfoProps` stand-in. Only the socket, the capabilities
 * HTTP fetch, the audio manager, the spectrum pane and the icons are
 * stand-ins. Named `*.isolated.test.ts`: it mocks `http-client`; components
 * and stores share one module graph for this file.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { createClassComponent } from 'svelte/legacy';
import { validateCapabilities, type Capabilities } from '$lib/types/capabilities';
import type { MemoryChannelTag, ServerState } from '$lib/types/state';
import { MockWebSocket, instances } from './support/fake-ws-backend';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import * as wsClient from '$lib/transport/ws-client';
import * as radioStore from '$lib/stores/radio.svelte';
import * as capabilitiesStore from '$lib/stores/capabilities.svelte';
import { resetCommandLifecycle } from '$lib/stores/commands.svelte';
import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
import { memoryChannelTag, toVfoProps } from '$lib/runtime/props/panel-props';
import MobileRadioLayout from '../../../components-v2/layout/MobileRadioLayout.svelte';
import VfoSurface from '../../../semantic/VfoSurface.svelte';
import fixture from './fixtures/ftx1-memory-tuning-wire.json';

vi.mock('../../../components/spectrum/SpectrumPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('lucide-svelte', () => {
  const S = function () { return {}; };
  return {
    Settings: S, ChevronLeft: S, ChevronRight: S, ChevronsLeft: S, ChevronsRight: S,
    Mic: S, MicOff: S, Sliders: S, Radio: S,
  };
});
vi.mock('$lib/audio/audio-manager', () => ({
  audioManager: {
    onChange: () => () => {}, getAppliedAudioConfig: () => null,
    onTxAudioDied: () => () => {}, setOperatorNotifier: vi.fn(),
    start: vi.fn(), stop: vi.fn(), setVolume: vi.fn(), toggleMute: vi.fn(),
  },
}));
const txHost = vi.hoisted(() => ({ current: undefined as unknown }));
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => txHost.current,
}));
const fetchCapabilities = vi.hoisted(() => vi.fn());
vi.mock('../http-client', async (importOriginal) => ({
  ...await importOriginal<typeof import('../http-client')>(), fetchCapabilities }));

/** One state frame exactly as the server sent it. */
type Frame = Record<string, unknown> & {
  set?: Array<[string[], unknown]>;
  data?: Record<string, unknown>;
};
interface Replay {
  capabilities: Record<string, unknown>;
  frames: Frame[];
  lateJoin: Frame;
}
const replay = fixture as unknown as Replay;
const caps: Capabilities = validateCapabilities(structuredClone(replay.capabilities));

type MemoryTuning = Pick<ServerState, 'tuningSource' | 'memoryChannel' | 'memoryChannelName'>;

/** The tag exactly as the one derivation builds it from the tuning leaves. */
const tagOf = (tuning: MemoryTuning): MemoryChannelTag | null => memoryChannelTag(tuning);

const MEMORY: MemoryTuning = { tuningSource: 'memory', memoryChannel: 25, memoryChannelName: 'TEST RPT' };

/** The value a delta frame writes to one top-level state leaf, if it does. */
function leafOf(frame: Frame, leaf: string): { found: true; value: unknown } | { found: false } {
  const entry = frame.set?.find(([path]) => path.length === 1 && path[0] === leaf);
  return entry === undefined ? { found: false } : { found: true, value: entry[1] };
}

const state = () => radioStore.getRadioState();
/** The counter the client holds, as the store exposes it. */
const counters = () => {
  const held = state() as unknown as Record<string, unknown>;
  return { publicStateSeq: held.publicStateSeq, stateRevision: held.stateRevision };
};

interface Session {
  deliver: (frame: Frame) => void;
  socket: MockWebSocket;
}

let unmountLayout: (() => Promise<void>)[] = [];
let originalWebSocket: typeof WebSocket;

/** Bring the FTX-1 up the way the browser does: its capabilities into the
 *  store, the socket open, the first frame the server sent delivered. */
function connect(): Session {
  fetchCapabilities.mockResolvedValue(caps);
  txHost.current = new ManagedAppTxHarness().controller;
  expect(capabilitiesStore.setCapabilities(caps)).toBe(true);
  wsClient.connect('ws://test/api/v1/ws');
  const socket = instances[0];
  socket.simulateOpen();
  const deliver = (frame: Frame) => {
    socket.simulateMessage(JSON.stringify({ type: 'state_update', data: structuredClone(frame) }));
    flushSync();
  };
  deliver(replay.frames[0]);
  // The store accepted the served document as it is.
  expect(state()).not.toBeNull();
  return { deliver, socket };
}

beforeEach(() => {
  instances.length = 0;
  unmountLayout = [];
  originalWebSocket = globalThis.WebSocket;
  // @ts-expect-error install the mock as the global WebSocket constructor
  globalThis.WebSocket = MockWebSocket;
});

afterEach(async () => {
  for (const unmountComponent of unmountLayout) await unmountComponent();
  unmountLayout = [];
  while (document.body.firstChild) document.body.removeChild(document.body.firstChild);
  wsClient.disconnect();
  radioStore.resetRadioState();
  capabilitiesStore.clearCapabilities();
  resetCommandLifecycle();
  txHost.current = undefined;
  globalThis.WebSocket = originalWebSocket;
  vi.clearAllMocks();
});

describe('the memory tag through the real state path (MOR-5759)', () => {
  const everywhere = () => [
    memoryChannelTag(state()),
    toVfoProps(state(), 'main').memoryTag ?? null,
    (() => {
      const view = toRadioViewModel(state(), capabilitiesStore.getCapabilities());
      return view !== null && Object.hasOwn(view, 'memoryTag') ? view.memoryTag : null;
    })(),
  ];

  /** Deliver one frame and check that the client kept the producer's own
   *  counters: a delta that carried a counter of its own making would show
   *  here as a store that no longer holds what the server sent. */
  const replayed = (session: Session, index: number) => {
    const frame = replay.frames[index];
    const revisionBefore = counters().stateRevision;
    session.deliver(frame);
    const seq = leafOf(frame, 'publicStateSeq');
    const revision = leafOf(frame, 'stateRevision');
    if (!seq.found) throw new Error(`frame ${index} carries no publicStateSeq`);
    expect(counters()).toEqual({
      publicStateSeq: seq.value,
      stateRevision: revision.found ? revision.value : revisionBefore,
    });
    return frame;
  };

  it('FTX-1: the producer\'s frames carry the tag to every reader, and back to none', () => {
    const session = connect();
    const [first, vfo, recall, , , back] = replay.frames;
    expect(first.type).toBe('full');
    // The snapshot: tuning leaves unread, the delivery counter at 1.
    expect(first.data).toMatchObject({ tuningSource: null, memoryChannel: null, publicStateSeq: 1 });
    expect(counters()).toEqual({ publicStateSeq: 1, stateRevision: 9 });
    expect(everywhere()).toEqual([null, null, null]);

    // The radio reports VFO mode: one leaf delta, observed by the slow lane.
    expect(leafOf(replayed(session, 1), 'tuningSource')).toEqual({ found: true, value: 'vfo' });
    expect(vfo.deltaVersion).toBe(2);
    expect(everywhere()).toEqual([null, null, null]);

    // The recall: the tag follows the producer's next leaf delta.
    expect(leafOf(replayed(session, 2), 'tuningSource')).toEqual({ found: true, value: 'memory' });
    expect(recall.set).toEqual(expect.arrayContaining([
      [['memoryChannel'], 25], [['memoryChannelName'], 'TEST RPT'],
    ]));
    expect(everywhere()).toEqual(Array(3).fill(tagOf(MEMORY)));
    expect(toVfoProps(state(), 'sub').memoryTag).toBeUndefined();

    // Two live-metadata frames (the command's own client leaving): the tag stays.
    replayed(session, 3);
    replayed(session, 4);
    expect(everywhere()).toEqual(Array(3).fill(tagOf(MEMORY)));

    // The VFO select: applied on a counter well past 1, it carries the tag away.
    expect(counters().publicStateSeq).toBe(5);
    expect(leafOf(replayed(session, 5), 'tuningSource')).toEqual({ found: true, value: 'vfo' });
    expect(back.set).toEqual(expect.arrayContaining([[['memoryChannel'], null]]));
    expect(everywhere()).toEqual([null, null, null]);
    expect(counters()).toEqual({ publicStateSeq: 6, stateRevision: 31 });
  });

  it('a client that connects later starts from memory mode and the server\'s own counters', () => {
    const session = connect();
    const late = structuredClone(replay.lateJoin);
    expect(late.type).toBe('full');
    expect(late.data).toMatchObject({ ...MEMORY, publicStateSeq: 10 });
    session.deliver(late);
    expect(counters()).toEqual({ publicStateSeq: 10, stateRevision: 34 });
    expect(everywhere()).toEqual(Array(3).fill(tagOf(MEMORY)));
  });

  it('the live phone layout draws the tag on recall, keeps it through a rotation, drops it on the VFO update', () => {
    const session = connect();
    const target = document.createElement('div');
    document.body.appendChild(target);
    const layout = mount(MobileRadioLayout, { target });
    unmountLayout.push(() => unmount(layout));
    flushSync();
    const tags = (scope: string) => target.querySelectorAll(`${scope} [data-memory-tag]`);
    const drawn = (scope: string) => {
      const tag = tags(scope);
      expect(tag).toHaveLength(1);
      expect(tag[0].textContent?.trim()).toBe('MEM 25 · TEST RPT');
      expect(tag[0].getAttribute('data-memory-tag-form')).toBe('full');
    };
    expect(target.querySelector('.m-layout')).not.toBeNull();
    expect(tags('.m-layout')).toHaveLength(0);

    // In VFO mode, read by the radio: still no tag.
    replayed(session, 1);
    expect(tags('.m-layout')).toHaveLength(0);

    // The recall reaches the mounted layout through the real props mapper.
    replayed(session, 2);
    drawn('.m-vfo-meta');
    expect(target.querySelectorAll('[data-memory-tag]')).toHaveLength(1);

    // Same mounted layout, same radio state, turned to landscape: the
    // landscape frequency line draws the same tag, once.
    rotate(true);
    expect(target.querySelector('.m-landscape')).not.toBeNull();
    drawn('.m-ls-vfo');
    expect(target.querySelectorAll('[data-memory-tag]')).toHaveLength(1);
    replayed(session, 3);
    replayed(session, 4);
    drawn('.m-ls-vfo');

    // The radio returns to VFO mode: neither orientation draws a tag.
    replayed(session, 5);
    expect(target.querySelectorAll('[data-memory-tag]')).toHaveLength(0);
    rotate(false);
    expect(target.querySelector('.m-layout')).not.toBeNull();
    expect(target.querySelectorAll('[data-memory-tag]')).toHaveLength(0);
  });

  it('the Standard VFO surface draws the same tag in the main tray, and drops it on the VFO update', () => {
    const session = connect();
    const target = document.createElement('div');
    document.body.appendChild(target);
    // The view model the surfaces read, derived from the real store through
    // the real adapter — handed on again as each frame lands, as the App does.
    const viewModel = () => {
      const view = toRadioViewModel(state(), capabilitiesStore.getCapabilities());
      expect(view).not.toBeNull();
      return view!;
    };
    const surface = createClassComponent({
      component: VfoSurface, target, props: { viewModel: viewModel(), appearance: 'standard' as const },
    });
    unmountLayout.push(async () => { surface.$destroy(); });
    const refresh = () => {
      surface.$set({ viewModel: viewModel() });
      flushSync();
    };
    const trayTag = () => target.querySelector('[data-tray-tab="mem"] [data-memory-tag]');
    expect(trayTag()).toBeNull();
    replayed(session, 1);
    refresh();
    expect(trayTag()).toBeNull();

    replayed(session, 2);
    refresh();
    expect(trayTag()?.textContent?.trim()).toBe('MEM 25 · TEST RPT');
    expect(target.querySelectorAll('[data-memory-tag]')).toHaveLength(1);

    replayed(session, 5);
    refresh();
    expect(target.querySelector('[data-tray-tab="mem"]')).toBeNull();
    expect(target.querySelectorAll('[data-memory-tag]')).toHaveLength(0);
  });
});

/** Rotate the device: the layout decides the orientation on resize. */
function rotate(landscape: boolean): void {
  Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: landscape ? 844 : 390 });
  Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: landscape ? 390 : 844 });
  window.dispatchEvent(new Event('resize'));
  flushSync();
}

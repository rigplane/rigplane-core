/**
 * MOR-4213 — the Now Playing lookup debounce is armed by a frequency change,
 * not by every state delivery.
 *
 * The status bar's identification effect read the active frequency straight
 * from the radio state, so every delivery (tens per second) re-ran it; its
 * cleanup cleared the 800 ms debounce and it armed a new one. While the radio
 * streamed state the timer never fired (QA trace: 69 timers armed per second,
 * none fired) and the lookup never ran.
 *
 * The lookup goes through the REAL `SystemController` and its HTTP request;
 * only the network is faked. Its replies are the producer's own documents:
 * the `/api/v1/eibi/identify` route's own replies, committed as a fixture (regenerate
 * with `uv run python scripts/gen_frontend_producer_fixtures.py`; currency
 * pinned by `tests/web/test_frontend_producer_fixtures.py`). The suite must
 * not spawn `uv run python` at test time: on a saturated 4-CPU slot the
 * interpreter start alone outlasts the subprocess wall budget (MOR-4214,
 * run 44869233407: `spawnSync uv ETIMEDOUT`).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import type { EibiResult, EibiStation } from '$lib/runtime/system-controller';
import eibiIdentifyReplies from './fixtures/eibi-identify-replies.json';

vi.mock('$lib/stores/connection.svelte', () => ({
  getRadioLinkState: vi.fn(() => 'connected'),
  getRadioStatus: vi.fn(() => 'connected'),
  getConnectionStatus: vi.fn(() => 'connected'),
  isAudioConnected: vi.fn(() => false),
  getWsConnected: vi.fn(() => true),
  getRadioPowerOn: vi.fn(() => true),
  getRigConnected: vi.fn(() => true),
  getRadioReady: vi.fn(() => true),
  getRadioHealth: vi.fn(() => null),
}));

vi.mock('$lib/stores/capabilities.svelte', () => ({
  hasAnyScope: vi.fn(() => false),
  hasAudio: vi.fn(() => false),
  hasSpectrum: vi.fn(() => false),
  hasCapability: vi.fn(() => false),
}));

vi.mock('$lib/stores/layout.svelte', () => ({
  getLayoutMode: vi.fn(() => 'standard'),
  setLayoutMode: vi.fn(),
}));

vi.mock('$lib/runtime/adapters/panel-adapters', async () => {
  const { activeFrequencyProbe } = await import('./support/active-frequency-probe.svelte');
  return {
    getActiveFrequencyHz: () => activeFrequencyProbe.read(),
    getActiveMode: () => activeFrequencyProbe.readMode(),
  };
});

vi.mock('$lib/runtime', async () => {
  const { SystemController } = await import('$lib/runtime/system-controller');
  const { scopeLines } = await import('./support/scope-lines');
  return {
    runtime: {
      defaultScopeStatus: {
        source: null,
        available: false,
        resourceSelected: false,
        demand: 0,
        lifecycle: 'inactive',
        transport: 'disconnected',
        frameSeen: false,
      },
      system: new SystemController(),
      scope: { stream: () => scopeLines },
    },
  };
});

import { resetBandPlanRegionForTests, selectBandPlanRegion } from '$lib/stores/band-plan-region.svelte';
import StatusBar from '../StatusBar.svelte';
import { resetScopeLinesForTests, scopeLines } from './support/scope-lines';

type TxSnapshot = { radioTx: 'off' | 'on' | 'unknown'; txRisk: 'none' | 'uncertain' | 'confirmed-on' };

const txHarness = vi.hoisted(() => {
  const listeners = new Set<(snap: TxSnapshot) => void>();
  let current: TxSnapshot = { radioTx: 'off', txRisk: 'none' };
  return {
    controller: {
      snapshot: () => current,
      subscribe: (listener: (snap: TxSnapshot) => void) => {
        listeners.add(listener);
        return () => { listeners.delete(listener); };
      },
    },
    publish(next: TxSnapshot) {
      current = next;
      for (const listener of [...listeners]) listener(current);
    },
    reset() {
      current = { radioTx: 'off', txRisk: 'none' };
      listeners.clear();
    },
  };
});

vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => txHarness.controller,
}));
import { activeFrequencyProbe } from './support/active-frequency-probe.svelte';

const STATION_A_HZ = 14_074_000;
const STATION_B_HZ = 7_074_000;
/** Outside the amateur segments; the other two are inside. */
const STATION_C_HZ = 9_420_000;
/** Broadcast in IARU-R1, an amateur segment in US: the region-switch frequency. */
const REGION_SWITCH_HZ = 7_270_000;

/** One reply per frequency, built by Core itself. */
const identifyReplies = eibiIdentifyReplies as unknown as Record<number, EibiResult>;

/** The server's band-plan region — another tab switches it behind this one's back. */
let serverRegion = 'US';

function regionSwitchEntry(onAirForS: number): EibiStation {
  return {
    station: 'Evening Service', freq_khz: 7270,
    language_name: 'English', country: 'GRC', target: 'Eu', remarks: '',
    band: '41m', days: '', time_str: '0000-2400',
    on_air: true, on_air_for_s: onAirForS,
  };
}

const fetchMock = vi.fn(async (input: string | URL | Request, init?: { method?: string; body?: unknown }): Promise<Response> => {
  const url = new URL(String(input), 'http://station.test');
  if (url.pathname === '/api/v1/band-plan/config') {
    // The shared server config: a POST from any tab moves it for every tab.
    if (String(init?.method).toUpperCase() === 'POST') {
      try {
        const asked = (JSON.parse(String(init?.body)) as { region?: unknown }).region;
        if (typeof asked === 'string' && asked !== '') serverRegion = asked;
      } catch { /* keep the current region */ }
    }
    return new Response(
      JSON.stringify({ region: serverRegion, availableRegions: ['US', 'IARU-R1', 'IARU-R2', 'IARU-R3'] }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    );
  }
  if (url.pathname === '/api/v1/eibi/identify') {
    const freq = Number(url.searchParams.get('freq'));
    const fixture = identifyReplies[freq];
    if (fixture !== undefined) {
      // The committed reply, classified with the region currently in effect.
      return new Response(JSON.stringify({ ...fixture, region: serverRegion }), { status: 200 });
    }
    if (freq === REGION_SWITCH_HZ) {
      return new Response(JSON.stringify({
        stations: [regionSwitchEntry(2)], freq_hz: freq,
        amateur: serverRegion === 'US', region: serverRegion,
      }), { status: 200 });
    }
  }
  return new Response('not found', { status: 404 });
});

/** The identification requests the status bar sent, in order. */
const identifyRequests = () => fetchMock.mock.calls
  .map(([input]) => String(input))
  .filter((url) => url.startsWith('/api/v1/eibi/identify'));

describe('StatusBar Now Playing debounce (MOR-4213)', () => {
  let target: HTMLElement | null = null;
  let instance: object | null = null;

  beforeEach(() => {
    vi.useFakeTimers();
    fetchMock.mockClear();
    vi.stubGlobal('fetch', fetchMock);
    serverRegion = 'US';
    activeFrequencyProbe.frequencyHz = STATION_A_HZ;
    activeFrequencyProbe.mode = 'AM';
    resetBandPlanRegionForTests();
    resetScopeLinesForTests();
    txHarness.reset();
  });

  afterEach(() => {
    if (instance) unmount(instance);
    instance = null;
    target?.remove();
    target = null;
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  function mountBar(): void {
    target = document.createElement('div');
    document.body.appendChild(target);
    instance = mount(StatusBar, { target }) as object;
    flushSync();
  }

  /** `count` deliveries 25 ms apart (the measured state rate), frequency unchanged. */
  async function deliveries(count: number): Promise<void> {
    for (let i = 0; i < count; i += 1) {
      await vi.advanceTimersByTimeAsync(25);
      activeFrequencyProbe.deliver();
      flushSync();
    }
  }

  it('state deliveries with an unchanged frequency do not re-arm the debounce', async () => {
    mountBar();
    const armed = vi.spyOn(globalThis, 'setTimeout');
    await deliveries(40);
    const identifyArms = armed.mock.calls.filter(([, delay]) => delay === 800);
    armed.mockRestore();
    expect(identifyArms).toHaveLength(0);
    // The debounce armed at mount fired 800 ms in, while deliveries kept coming.
    expect(identifyRequests()).toEqual([`/api/v1/eibi/identify?freq=${STATION_A_HZ}`]);
    flushSync();
    expect(target!.querySelector('.np-station')?.textContent).toBe('Station A');
  });

  it('a frequency change still restarts the debounce', async () => {
    mountBar();
    await vi.advanceTimersByTimeAsync(400);
    activeFrequencyProbe.frequencyHz = STATION_B_HZ;
    activeFrequencyProbe.deliver();
    flushSync();
    await vi.advanceTimersByTimeAsync(799);
    expect(identifyRequests()).toEqual([]);
    await vi.advanceTimersByTimeAsync(1);
    expect(identifyRequests()).toEqual([`/api/v1/eibi/identify?freq=${STATION_B_HZ}`]);
  });

  it('a lookup skipped while the popup is open runs for the current frequency once it closes', async () => {
    mountBar();
    await vi.advanceTimersByTimeAsync(800);
    flushSync();
    expect(target!.querySelector('.np-station')?.textContent).toBe('Station A');
    target!.querySelector<HTMLButtonElement>('button.now-playing')!.click();
    flushSync();
    expect(target!.querySelector('.np-detail')).not.toBeNull();

    // Tuned elsewhere while the popup is open: the debounce expires, deliveries keep coming.
    activeFrequencyProbe.frequencyHz = STATION_B_HZ;
    activeFrequencyProbe.deliver();
    flushSync();
    await deliveries(40);
    expect(identifyRequests()).toEqual([`/api/v1/eibi/identify?freq=${STATION_A_HZ}`]);

    target!.querySelector<HTMLButtonElement>('button.np-close')!.click();
    flushSync();
    await deliveries(40);
    flushSync();
    expect(identifyRequests()).toEqual([
      `/api/v1/eibi/identify?freq=${STATION_A_HZ}`,
      `/api/v1/eibi/identify?freq=${STATION_B_HZ}`,
    ]);
    expect(target!.querySelector('.np-station')?.textContent).toBe('Station B');
  });

  it('names the entry as scheduled, not as heard (MOR-6492)', async () => {
    mountBar();
    await vi.advanceTimersByTimeAsync(800);
    flushSync();
    expect(target!.querySelector('.now-playing')?.textContent).toContain('By schedule');
    expect(target!.querySelector('.now-playing')?.textContent).not.toContain('LIVE');
    target!.querySelector<HTMLButtonElement>('button.now-playing')!.click();
    flushSync();
    const details = target!.querySelector('.np-detail')?.textContent;
    expect(details).toContain('0000-2400 UTC');
    expect(details).toContain('English');
    expect(details).toContain('NAm');
  });

  describe('when the shown timetable entry ends (MOR-6492)', () => {
    const shown = identifyReplies[STATION_A_HZ].stations[0];
    const endsInMs = Number(shown.on_air_for_s) * 1000;
    const ask = `/api/v1/eibi/identify?freq=${STATION_A_HZ}`;

    beforeEach(async () => {
      mountBar();
      await vi.advanceTimersByTimeAsync(800);
      flushSync();
      expect(target!.querySelector('.np-station')?.textContent).toBe('Station A');
      // The next answer: nothing is scheduled any more.
      fetchMock.mockImplementationOnce(async () => new Response(
        JSON.stringify({ stations: [], freq_hz: STATION_A_HZ, amateur: true, region: 'US' }), { status: 200 },
      ));
    });

    it('asks again at the end, not before, and drops the ended entry', async () => {
      await vi.advanceTimersByTimeAsync(endsInMs - 1);
      expect(identifyRequests()).toEqual([ask]);
      await vi.advanceTimersByTimeAsync(1);
      flushSync();
      expect(identifyRequests()).toEqual([ask, ask]);
      expect(target!.querySelector('.now-playing')).toBeNull();
      // Nothing shown, nothing left to end.
      await vi.advanceTimersByTimeAsync(2 * endsInMs);
      expect(identifyRequests()).toHaveLength(2);
    });

    it('waits while the details are open and asks when they close', async () => {
      target!.querySelector<HTMLButtonElement>('button.now-playing')!.click();
      flushSync();
      await vi.advanceTimersByTimeAsync(endsInMs + 60_000);
      expect(identifyRequests()).toEqual([ask]);
      target!.querySelector<HTMLButtonElement>('button.np-close')!.click();
      flushSync();
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(identifyRequests()).toEqual([ask, ask]);
      expect(target!.querySelector('.now-playing')).toBeNull();
    });
  });

  describe('amateur segments (MOR-6492)', () => {
    const shownStation = () => target!.querySelector('.np-station')?.textContent ?? null;

    async function tuned(frequencyHz: number, mode: string | null): Promise<void> {
      activeFrequencyProbe.frequencyHz = frequencyHz;
      activeFrequencyProbe.mode = mode;
      mountBar();
      await vi.advanceTimersByTimeAsync(800);
      flushSync();
      expect(identifyRequests()).toHaveLength(1);
    }

    function setMode(mode: string): void {
      activeFrequencyProbe.mode = mode;
      activeFrequencyProbe.deliver();
      flushSync();
    }

    it.each(['LSB', 'USB', 'CW', 'FM', null])('without a panorama shows no station in %s', async (mode) => {
      await tuned(STATION_B_HZ, mode);
      expect(shownStation()).toBeNull();
    });

    it.each(['AM', 'AM-N', 'SAM'])('shows the station in %s', async (mode) => {
      await tuned(STATION_B_HZ, mode);
      expect(shownStation()).toBe('Station B');
    });

    it.each(['LSB', 'AM', null])('outside them shows the station in %s', async (mode) => {
      await tuned(STATION_C_HZ, mode);
      expect(shownStation()).toBe('Station C');
    });

    it('follows a mode change and is not left frozen by an open popup', async () => {
      await tuned(STATION_B_HZ, 'AM');
      target!.querySelector<HTMLButtonElement>('button.now-playing')!.click();
      flushSync();
      expect(target!.querySelector('.np-detail')).not.toBeNull();
      setMode('LSB');
      expect(shownStation()).toBeNull();
      setMode('AM');
      expect(shownStation()).toBe('Station B');
      expect(target!.querySelector('.np-detail')).toBeNull();
    });

    it('in LSB names a probable station while its carrier is in the panorama', async () => {
      await tuned(STATION_B_HZ, 'LSB');
      const lines = async (carrierHz: number | null) => {
        for (let i = 0; i < 25; i += 1) {
          scopeLines.send(STATION_B_HZ, carrierHz);
          await vi.advanceTimersByTimeAsync(250);
        }
        flushSync();
      };
      await lines(null);
      expect(shownStation()).toBeNull();
      await lines(STATION_B_HZ);
      expect(shownStation()).toBe('Probably: Station B');
      expect(target!.querySelector('.now-playing')?.textContent).toContain('By schedule');
      setMode('AM');
      expect(shownStation()).toBe('Station B');
      setMode('LSB');
      expect(shownStation()).toBeNull();
      await lines(STATION_B_HZ);
      expect(shownStation()).toBe('Probably: Station B');
      await lines(null);
      expect(shownStation()).toBeNull();
    });

    it('asks again when the band-plan region changes', async () => {
      await tuned(STATION_B_HZ, 'LSB');
      expect(await selectBandPlanRegion('IARU-R1')).toBe(true);
      flushSync();
      await vi.advanceTimersByTimeAsync(800);
      expect(identifyRequests()).toHaveLength(2);
    });

    it('a late reply for the previous region never overwrites the newer hint', async () => {
      // The same frequency in two regions: the US request is held open and
      // answers LAST, after the IARU-R1 one.
      activeFrequencyProbe.frequencyHz = STATION_B_HZ;
      activeFrequencyProbe.mode = 'AM';
      mountBar();
      let resolveFirst!: (response: Response) => void;
      fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveFirst = resolve; }));
      await vi.advanceTimersByTimeAsync(800);
      expect(identifyRequests()).toHaveLength(1);
      expect(await selectBandPlanRegion('IARU-R1')).toBe(true);
      flushSync();
      let resolveSecond!: (response: Response) => void;
      fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveSecond = resolve; }));
      await vi.advanceTimersByTimeAsync(800);
      expect(identifyRequests()).toHaveLength(2);
      const replyFor = (station: string, region: string) => new Response(JSON.stringify({
        stations: [{ ...identifyReplies[STATION_B_HZ].stations[0], station }],
        freq_hz: STATION_B_HZ, amateur: true, region,
      }), { status: 200 });
      resolveSecond(replyFor('Station R1', 'IARU-R1'));
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(shownStation()).toBe('Station R1');
      resolveFirst(replyFor('Station US', 'US'));
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(shownStation()).toBe('Station R1');
      expect(identifyRequests()).toHaveLength(2);
    });

    it('another tab region switch re-classifies the frequency and drops the old hint', async () => {
      // Tab A (this bar): IARU-R1 locally and on the server. 7.270 MHz LSB
      // is broadcast there, so the hint shows with no carrier at all.
      expect(await selectBandPlanRegion('IARU-R1')).toBe(true);
      activeFrequencyProbe.frequencyHz = REGION_SWITCH_HZ;
      activeFrequencyProbe.mode = 'LSB';
      mountBar();
      await vi.advanceTimersByTimeAsync(800);
      flushSync();
      expect(shownStation()).toBe('Evening Service');
      // Tab B switches the shared server region to US, where 7.270 MHz is
      // an amateur segment. This tab learns it from its next lookup: the
      // entry's expiry re-asks under the old region, the reply carries the
      // new one, the stale classification is dropped, the config reloads,
      // and the re-ask under US needs a carrier — the old hint is gone.
      serverRegion = 'US';
      await vi.advanceTimersByTimeAsync(2000);
      flushSync();
      await vi.advanceTimersByTimeAsync(800);
      flushSync();
      expect(identifyRequests()).toHaveLength(3);
      expect(shownStation()).toBeNull();
      // And the new classification confirms on a carrier, as a probable one.
      for (let i = 0; i < 25; i += 1) {
        scopeLines.send(REGION_SWITCH_HZ, REGION_SWITCH_HZ);
        await vi.advanceTimersByTimeAsync(250);
      }
      flushSync();
      expect(shownStation()).toBe('Probably: Evening Service');
    });

    it('drops a late reply for the frequency already left', async () => {
      activeFrequencyProbe.frequencyHz = STATION_A_HZ;
      activeFrequencyProbe.mode = 'AM';
      mountBar();
      let resolveFirst!: (response: Response) => void;
      fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveFirst = resolve; }));
      await vi.advanceTimersByTimeAsync(800);
      expect(identifyRequests()).toEqual([`/api/v1/eibi/identify?freq=${STATION_A_HZ}`]);
      // Away to B while the A reply is still in flight. The B request only
      // leaves after its own 800 ms debounce, so the epoch cannot catch the
      // late A reply — the tuning at receipt can.
      activeFrequencyProbe.frequencyHz = STATION_B_HZ;
      activeFrequencyProbe.deliver();
      flushSync();
      await vi.advanceTimersByTimeAsync(799);
      expect(identifyRequests()).toHaveLength(1);
      resolveFirst(new Response(JSON.stringify(identifyReplies[STATION_A_HZ]), { status: 200 }));
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(target!.querySelector('.np-station')).toBeNull();
      await vi.advanceTimersByTimeAsync(1);
      flushSync();
      expect(identifyRequests()).toEqual([
        `/api/v1/eibi/identify?freq=${STATION_A_HZ}`,
        `/api/v1/eibi/identify?freq=${STATION_B_HZ}`,
      ]);
      expect(target!.querySelector('.np-station')?.textContent).toBe('Station B');
    });

    it('losing the frequency clears the stale hint with no new request', async () => {
      mountBar();
      await vi.advanceTimersByTimeAsync(800);
      flushSync();
      expect(target!.querySelector('.np-station')?.textContent).toBe('Station A');
      expect(identifyRequests()).toHaveLength(1);
      // The entry's expiry re-asks under a held reply; the frequency is
      // lost while it is in flight. The late reply has no tuning to bind
      // to, and with no lookup armed nothing will replace it — so it is
      // dropped, and the stale hint is already gone.
      let resolveLate!: (response: Response) => void;
      fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveLate = resolve; }));
      await vi.advanceTimersByTimeAsync(3_600_000);
      expect(identifyRequests()).toHaveLength(2);
      activeFrequencyProbe.frequencyHz = null;
      activeFrequencyProbe.deliver();
      flushSync();
      resolveLate(new Response(JSON.stringify(identifyReplies[STATION_A_HZ]), { status: 200 }));
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(target!.querySelector('.now-playing')).toBeNull();
      await vi.advanceTimersByTimeAsync(10_000);
      flushSync();
      expect(identifyRequests()).toHaveLength(2);
      // Back on the frequency: the cleared tracking re-asks instead of
      // staying dead on the old frequency.
      activeFrequencyProbe.frequencyHz = STATION_A_HZ;
      activeFrequencyProbe.deliver();
      flushSync();
      await vi.advanceTimersByTimeAsync(800);
      flushSync();
      expect(identifyRequests()).toHaveLength(3);
      expect(target!.querySelector('.np-station')?.textContent).toBe('Station A');
    });

    it('a panorama reset drops the probable hint with no new lines', async () => {
      await tuned(STATION_B_HZ, 'LSB');
      for (let i = 0; i < 25; i += 1) {
        scopeLines.send(STATION_B_HZ, STATION_B_HZ);
        await vi.advanceTimersByTimeAsync(250);
      }
      flushSync();
      expect(shownStation()).toBe('Probably: Station B');
      scopeLines.publishGeometry(null);
      flushSync();
      expect(shownStation()).toBeNull();
    });

    it('a confirmed transmission clears the hint with no new panorama lines', async () => {
      await tuned(STATION_B_HZ, 'LSB');
      const lines = async (carrierHz: number | null) => {
        for (let i = 0; i < 25; i += 1) {
          scopeLines.send(STATION_B_HZ, carrierHz);
          await vi.advanceTimersByTimeAsync(250);
        }
        flushSync();
      };
      await lines(null);
      expect(shownStation()).toBeNull();
      await lines(STATION_B_HZ);
      expect(shownStation()).toBe('Probably: Station B');
      // Our own transmission is confirmed: the hint goes at once, with no
      // new panorama line to poll it — and the window is dropped, so the
      // pre-TX lines cannot re-confirm it once the key is up.
      txHarness.publish({ radioTx: 'on', txRisk: 'confirmed-on' });
      flushSync();
      expect(shownStation()).toBeNull();
      txHarness.publish({ radioTx: 'off', txRisk: 'none' });
      flushSync();
      await lines(null);
      expect(shownStation()).toBeNull();
    });
  });
});

/** MOR-7061: the legacy left sidebar draws no panel whose every control a receive-only radio refuses. */
import { afterEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { Capabilities } from '$lib/types/capabilities';

const loaded = vi.hoisted(() => ({ caps: {} as Partial<Capabilities> }));
vi.mock('$lib/runtime', () => ({ runtime: { get caps() { return loaded.caps; } } }));
vi.mock('$lib/stores/capabilities.svelte', () => ({ hasCapability: vi.fn(() => true) }));
vi.mock('../../panels/RfFrontEnd.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/ModePanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/FilterPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/AgcPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/RitXitPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/AntennaPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/ScanPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/RxAudioPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/DspPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/TxPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../panels/CwPanel.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../controls/BandSelector.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));
vi.mock('../../controls/MemoryOpenButton.svelte', async () => ({ default: (await import('./SpectrumPanelStub.svelte')).default }));

import LeftSidebar from '../LeftSidebar.svelte';

const WRITES = ['rf-front-end', 'mode', 'filter', 'agc', 'rit-xit', 'band', 'scan', 'dsp', 'memory'];
let component: ReturnType<typeof mount> | undefined;

afterEach(() => {
  if (component) unmount(component);
  document.body.replaceChildren();
  localStorage.clear();
});

it.each([[{}, [...WRITES, 'rx-audio']], [{ receiveOnly: true }, ['rx-audio']]] as const)(
  'capabilities %j draw exactly %j', (caps, panels) => {
    loaded.caps = caps;
    localStorage.setItem('rigplane:panel-order', JSON.stringify([...WRITES, 'rx-audio']));
    const target = document.createElement('div');
    document.body.appendChild(target);
    component = mount(LeftSidebar, { target });
    flushSync();
    const ids = [...target.querySelectorAll('[data-panel-id]')].map((el) => el.getAttribute('data-panel-id')!);
    expect(ids.sort()).toEqual([...panels].sort());
  },
);

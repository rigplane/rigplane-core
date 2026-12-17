/**
 * MOR-5759 — the memory channel number and name in the main VFO block of the
 * Standard (desktop) layout. The one shared derivation (`memoryChannelTag`)
 * feeds `RadioViewModel.memoryTag`; only MAIN's active-slot panel draws it.
 */
import { afterEach, describe, expect, it } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { ComponentProps } from 'svelte';
import VfoSurface from '../VfoSurface.svelte';
import { topologyFixtures } from '../fixtures/topologies';
import { validateRadioViewModel, type RadioViewModel } from '../radio-view-model';
import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
import {
  FTX1_CAPABILITIES, FTX1_STATE,
} from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';

// Owner-observed FTX-1 state (2026-12-17): memory mode, channel 25 "Cape Coral".
const TAG = { channel: 25, name: 'Cape Coral', text: 'MEM 25 · Cape Coral' };
const MEMORY = { tuningSource: 'memory', memoryChannel: 25, memoryChannelName: 'Cape Coral' };

let components: ReturnType<typeof mount>[] = [];

function mountStandard(viewModel: RadioViewModel): HTMLElement {
  const target = document.createElement('div');
  document.body.appendChild(target);
  components.push(mount(VfoSurface, {
    target, props: { viewModel, appearance: 'standard' } as ComponentProps<typeof VfoSurface>,
  }));
  flushSync();
  return target;
}

const tags = (root: HTMLElement) => Array.from(root.querySelectorAll('[data-tray-tab="mem"]'));

afterEach(() => {
  components.forEach((component) => unmount(component));
  components = [];
  document.body.innerHTML = '';
});

describe('the radio view model carries the memory tag (MOR-5759)', () => {
  it('emits it in memory mode', () => {
    expect(toRadioViewModel({ ...FTX1_STATE, ...MEMORY }, FTX1_CAPABILITIES)?.memoryTag).toEqual(TAG);
  });

  it.each([
    ['VFO mode', { ...MEMORY, tuningSource: 'vfo' }],
    ['a null channel', { ...MEMORY, memoryChannel: null }],
    ['an unknown source string', { ...MEMORY, tuningSource: 'satellite' }],
  ])('omits the key with %s', (_label, overrides) => {
    const view = toRadioViewModel({ ...FTX1_STATE, ...overrides } as typeof FTX1_STATE, FTX1_CAPABILITIES);
    expect(view !== null && Object.hasOwn(view, 'memoryTag')).toBe(false);
  });

  it('round-trips through the view-model validator', () => {
    expect(validateRadioViewModel({ ...topologyFixtures['1/single'], memoryTag: TAG }).memoryTag)
      .toEqual(TAG);
  });
});

describe('the Standard VFO block draws the memory tag (MOR-5759)', () => {
  it('single receiver: the tag sits in the main block tray', () => {
    const root = mountStandard(validateRadioViewModel({ ...topologyFixtures['1/single'], memoryTag: TAG }));
    expect(tags(root)).toHaveLength(1);
    expect(tags(root)[0].textContent?.trim()).toBe('MEM 25 · Cape Coral');
  });

  it('shows only the number when the radio sent no name', () => {
    const root = mountStandard(validateRadioViewModel({
      ...topologyFixtures['1/single'], memoryTag: { ...TAG, name: null, text: 'MEM 25' },
    }));
    expect(tags(root)[0].textContent?.trim()).toBe('MEM 25');
  });

  it('draws no tag and adds no tray tab in VFO mode', () => {
    const root = mountStandard(topologyFixtures['1/single']);
    expect(tags(root)).toHaveLength(0);
    root.querySelectorAll('[data-tray-tab]').forEach((tab) => {
      expect(['band', 'ant', 'bw']).toContain(tab.getAttribute('data-tray-tab'));
    });
  });

  it('dual receiver: MAIN shows the tag, the sub receiver never does', () => {
    const root = mountStandard(validateRadioViewModel({ ...topologyFixtures['2/main_sub'], memoryTag: TAG }));
    expect(tags(root)).toHaveLength(1);
    expect(root.querySelector('[data-receiver-instrument="MAIN"] [data-tray-tab="mem"]')).not.toBeNull();
    expect(root.querySelector('[data-receiver-instrument="SUB"] [data-tray-tab="mem"]')).toBeNull();
  });

  it.each(['A', 'B'] as const)('A/B pair: the tag follows MAIN on VFO %s', (active) => {
    const base = topologyFixtures['1/ab'];
    const onActive = (vfo: RadioViewModel['vfos'][number]) =>
      vfo.slot.kind === 'slotted' && vfo.slot.id === active;
    const root = mountStandard(validateRadioViewModel({
      ...base,
      memoryTag: TAG,
      vfos: base.vfos.map((vfo) => ({ ...vfo, isActive: onActive(vfo), isActiveSlot: onActive(vfo) })),
    }));
    const other = active === 'A' ? 'B' : 'A';
    expect(tags(root)).toHaveLength(1);
    expect(root.querySelector(`[data-standard-vfo-slot="${active}"] [data-tray-tab="mem"]`)).not.toBeNull();
    expect(root.querySelector(`[data-standard-vfo-slot="${other}"] [data-tray-tab="mem"]`)).toBeNull();
  });
});

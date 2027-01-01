/**
 * MOR-6204 — the Memory-window opener is ONE shared control with the same
 * inner spacing in every place it is shown: the MEMORY panels of both
 * sidebars and the semantic memory instrument (the semantic placement is
 * pinned the same way in semantic-memory-wiring.component.test.ts). Before
 * this fix each sidebar drew its own bare grey button glued to the panel
 * heading and the left edge.
 *
 * Behaviour pinned here, through the real components:
 *  1. the shared opener renders the one UiButton look (class `ui-button`,
 *     `aria-haspopup="dialog"`, the translated label) inside the padded
 *     `.memory-open-panel` seat — the same inner spacing `.panel-body`
 *     gives the MODE and RX AUDIO controls — never glued to the panel
 *     heading or the left edge;
 *  2. a click opens the one shared Memory window and `aria-expanded`
 *     tracks it;
 *  3. both sidebars mount exactly that control in their MEMORY panel.
 *
 * Child panels are presentation stubs; the gate under test is the opener
 * itself. Isolated pool by name (`*.component.test.ts`).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { SemanticSurfaceName } from '../../../presentation/layouts/contract';

vi.mock('$lib/stores/capabilities.svelte', () => ({
  getCapabilities: () => null,
  hasCapability: vi.fn(() => true),
  hasAudioFft: vi.fn(() => true),
}));
vi.mock('$lib/runtime', () => ({ runtime: { caps: null } }));

// vi.mock factories are hoisted above the imports, so each stub is an
// inline factory (a shared const would not be initialised when the mock runs).
vi.mock('../../panels/RfFrontEnd.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/ModePanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/FilterPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/AgcPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/RitXitPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/AntennaPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/ScanPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../controls/BandSelector.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/RxAudioPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/DspPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/TxPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/CwPanel.svelte', () => ({ default: function S() { return {}; } }));
vi.mock('../../panels/audio-scope/AudioSpectrumPanel.svelte', () => ({ default: function S() { return {}; } }));

import LeftSidebar from '../LeftSidebar.svelte';
import RightSidebar from '../RightSidebar.svelte';
import MemoryOpenButton from '../../controls/MemoryOpenButton.svelte';
import {
  closeMemoryWindow, isMemoryWindowOpen,
} from '$lib/runtime/memory-window-state.svelte';

const LEFT_ALL = ['rf-front-end', 'mode', 'filter', 'agc', 'rit-xit', 'band', 'antenna', 'scan', 'memory'];
const RIGHT_ALL = ['rx-audio', 'audio-scope', 'dsp', 'tx', 'cw', 'memory'];

let mounted: ReturnType<typeof mount>[] = [];

function render(component: any, props: Record<string, unknown> = {}): HTMLElement {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(component, { target, props }));
  flushSync();
  return target;
}

beforeEach(() => {
  mounted = [];
  closeMemoryWindow();
  localStorage.setItem('rigplane:panel-order', JSON.stringify(LEFT_ALL));
  localStorage.setItem('rigplane:right-panel-order', JSON.stringify(RIGHT_ALL));
});

afterEach(() => {
  mounted.forEach((c) => unmount(c));
  closeMemoryWindow();
  document.body.innerHTML = '';
  localStorage.clear();
});

/** The one shared-opener contract, asserted against any rendered seat. */
function expectSharedOpener(seat: Element): HTMLButtonElement {
  const button = seat.querySelector<HTMLButtonElement>('button[data-testid="memory-open"]');
  expect(button, 'exactly one opener inside the padded seat').not.toBeNull();
  expect(seat.querySelectorAll('button')).toHaveLength(1);
  expect(button!.classList.contains('ui-button'), 'the shared UiButton look, never a bare grey button').toBe(true);
  expect(button!.getAttribute('aria-haspopup')).toBe('dialog');
  expect(button!.getAttribute('aria-expanded')).toBe('false');
  expect(button!.textContent?.trim(), 'the translated label').toBe('Memory');
  return button!;
}

describe('MOR-6204 — the shared Memory opener', () => {
  it('renders the UiButton look inside the padded seat, and a click opens the one window', () => {
    const host = render(MemoryOpenButton);
    const seat = host.querySelector('.memory-open-panel');
    expect(seat, 'the padded seat (the MODE / RX AUDIO panel-body spacing)').not.toBeNull();
    const button = expectSharedOpener(seat!);
    button.click();
    flushSync();
    expect(isMemoryWindowOpen(), 'the click opens the one shared Memory window').toBe(true);
    expect(button.getAttribute('aria-expanded')).toBe('true');
  });

  it.each([
    ['left', LeftSidebar],
    ['right', RightSidebar],
  ] as const)('the %s sidebar MEMORY panel mounts the same opener with the same spacing', (_side, sidebar) => {
    const host = render(sidebar, { declared: new Set<SemanticSurfaceName>() });
    const panel = host.querySelector('[data-panel-id="memory"]');
    expect(panel, 'the MEMORY panel').not.toBeNull();
    const seat = panel!.querySelector('.memory-open-panel');
    expect(seat, 'the MEMORY panel seats the opener in the shared padded wrapper').not.toBeNull();
    const button = expectSharedOpener(seat!);
    button.click();
    flushSync();
    expect(isMemoryWindowOpen(), 'the sidebar opener reaches the one shared window').toBe(true);
    expect(button.getAttribute('aria-expanded')).toBe('true');
  });
});

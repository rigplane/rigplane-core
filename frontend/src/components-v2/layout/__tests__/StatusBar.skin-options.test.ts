import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { getLayoutOptions, resolveLayoutDisplay, resolveLayoutSelection } from '$lib/local-extensions/host-ui';
import type { Capabilities } from '$lib/types/capabilities';
import { sdrTestLayout } from '../../../presentation/layouts/declarations';

/** Radio facts built from the real producer type — no casts. */
function makeCapabilities(overrides: Partial<Capabilities> = {}): Capabilities {
  return {
    model: 'IC-7610',
    scope: true,
    audio: true,
    tx: true,
    capabilities: ['scope', 'audio', 'tx', 'dual_rx'],
    receivers: 2,
    vfoScheme: 'main_sub',
    freqRanges: [{ start: 1_800_000, end: 30_000_000, label: 'HF' }],
    modes: ['USB', 'LSB', 'CW', 'AM', 'FM'],
    filters: ['WIDE', 'MID', 'NARROW'],
    audioConfig: { sampleRate: 48_000, channels: 1, codecs: ['pcm_f32le'] },
    webrtc: { available: false, enabled: false },
    txBands: null,
    stateContractVersion: 1,
    providerGeneration: 0,
    ...overrides,
  };
}

function readCatalogue(): string {
  return readFileSync('src/lib/local-extensions/host-ui.ts', 'utf8')
    + readFileSync('src/components-v2/layout/StatusBar.svelte', 'utf8');
}

/**
 * MOR-1257 F1 (independent verification) — `skinOptions` is typed
 * `Array<{ value: CanonicalLayoutMode; ... }>`, which makes adding the
 * QA-only `'dual-receiver-cockpit'` value here a compile error (`npm run
 * check`) — the mutant the verifier added survived at the *type* level
 * (`LayoutMode` widening had turned it into a clean compile) until that
 * annotation was restored.
 *
 * This is a redundant, cheaper-to-run pin for the same invariant: a
 * source-level check that catches the regression even in a test-only run
 * that skips `npm run check`. Source-based (not a mounted component test)
 * because StatusBar.svelte pulls in the full connection/runtime store
 * surface — importing it for real would need the same heavy mock scaffolding
 * App.svelte's own tests carry, for a check that doesn't need a live DOM.
 */
describe('StatusBar skinOptions (MOR-1257 F1)', () => {
  it('never lists the QA-only dual-receiver-cockpit value', () => {
    const source = readCatalogue();
    const match = source.match(/const skinOptions[^=]*=\s*\[([\s\S]*?)\n\s*\];/);
    expect(match, 'expected to find the skinOptions array literal').not.toBeNull();
    expect(match![1]).not.toMatch(/dual-receiver-cockpit/);
  });

  it('is typed CanonicalLayoutMode, not the wider LayoutMode', () => {
    const source = readCatalogue();
    expect(source).toMatch(/const skinOptions:\s*Array<\{\s*value:\s*CanonicalLayoutMode;/);
  });

  // MOR-2152 — `skinOptions` is a plain array with no compile-time guard tying
  // its membership to `CANONICAL_LAYOUT_MODES`: unlike the `contract.ts`
  // sync pins (which fail `npm run check` on a missing key), an omitted skin
  // here compiles cleanly and just leaves the id unreachable through the
  // picker. This is that missing guard for `peer-split`.
  it('lists peer-split with an LCD Peer Split label', () => {
    const source = readCatalogue();
    const match = source.match(/const skinOptions[^=]*=\s*\[([\s\S]*?)\n\s*\];/);
    expect(match, 'expected to find the skinOptions array literal').not.toBeNull();
    expect(match![1]).toMatch(/\{\s*value:\s*'peer-split',\s*label:\s*'LCD Peer Split',\s*hintKey:\s*'[^']+'\s*\}/);
  });

  it.each([
    ['panadapter-first', 'LCD Panadapter'],
  ])('lists production segmentline layout %s', (value, label) => {
    const source = readCatalogue();
    expect(source).toContain(`{ value: '${value}', label: '${label}', hintKey: `);
  });

  it('pins closed selector geometry independently of its longest option', () => {
    const source = readCatalogue();
    expect(source).toMatch(/\.skin-select\s*\{[^}]*box-sizing:\s*border-box;[^}]*inline-size:\s*128px;/s);
  });

  // MOR-6667 — one Standard entry, tooltips, and the receiver-aware filter,
  // read off the shared option list (capabilities built from the real
  // producer type; the null case is "not known yet", which must not drop).
  it('shows one Standard entry instead of AUTO and Standard', () => {
    for (const development of [true, false]) {
      const values = getLayoutOptions(development, null).map(option => option.value);
      expect(values).toContain('standard');
      expect(values).not.toContain('auto');
      expect(values.filter(value => value === 'standard')).toHaveLength(1);
    }
  });

  it('shows a saved auto as the Standard entry', () => {
    expect(resolveLayoutSelection('auto')).toBe('standard');
    expect(resolveLayoutSelection('standard')).toBe('standard');
    expect(resolveLayoutSelection('lcd-cockpit')).toBe('lcd-cockpit');
    expect(resolveLayoutDisplay('auto', true, null)).toBe('standard');
  });

  it('shows the retired layout preference as LCD Cockpit in either build', () => {
    for (const development of [true, false]) {
      const values = getLayoutOptions(development).map(option => option.value);
      expect(values).not.toContain('unified-instrument');
      expect(resolveLayoutDisplay('unified-instrument', development)).toBe('lcd-cockpit');
    }
  });


  it.each([null, 'desktop-v2'])('shows Standard when a hidden layout falls back to %s', fallbackLayoutId => {
    const originalFallback = sdrTestLayout.fallbackLayoutId;
    Object.assign(sdrTestLayout, { fallbackLayoutId });
    try {
      expect(resolveLayoutDisplay('sdr-test', false)).toBe('standard');
    } finally {
      Object.assign(sdrTestLayout, { fallbackLayoutId: originalFallback });
    }
  });

  it('keeps two-receiver layouts while capabilities are unknown, drops them on a one-receiver radio', () => {
    const dualOnly = ['peer-split', 'panadapter-first'];
    const oneReceiver = makeCapabilities({
      capabilities: ['scope', 'audio', 'tx'], vfoScheme: 'single', receivers: 1,
    });
    const twoReceivers = makeCapabilities();
    const unknown = getLayoutOptions(true, null).map(option => option.value);
    expect(unknown).toEqual(expect.arrayContaining(dualOnly));
    const one = getLayoutOptions(true, oneReceiver).map(option => option.value);
    expect(one.filter(value => dualOnly.includes(value))).toEqual([]);
    expect(one).toEqual(expect.arrayContaining(['standard', 'lcd-cockpit', 'lcd-scope']));
    const two = getLayoutOptions(true, twoReceivers).map(option => option.value);
    expect(two).toEqual(expect.arrayContaining(dualOnly));
  });

  it('binds a saved two-receiver layout to its manifest fallback on a one-receiver radio', () => {
    const oneReceiver = makeCapabilities({
      capabilities: ['scope', 'audio', 'tx'], vfoScheme: 'single', receivers: 1,
    });
    const twoReceivers = makeCapabilities();
    for (const layout of ['peer-split', 'panadapter-first'] as const) {
      // What the selector shows: the fallback `skins/registry.ts` mounts.
      expect(resolveLayoutDisplay(layout, true, oneReceiver)).toBe('lcd-cockpit');
      // What the radio can open stays listed while capabilities are unknown
      // or describe two receivers.
      expect(resolveLayoutDisplay(layout, true, null)).toBe(layout);
      expect(resolveLayoutDisplay(layout, true, twoReceivers)).toBe(layout);
    }
    expect(resolveLayoutDisplay('auto', true, oneReceiver)).toBe('standard');
  });

  it('carries a one-line tooltip for every entry', () => {
    const options = getLayoutOptions(true, null);
    expect(options.length).toBeGreaterThan(0);
    for (const option of options) {
      expect(option.hint.trim(), `hint of ${option.value}`).toMatch(/^[^\r\n]+$/);
    }
    expect(options.find(option => option.value === 'standard')?.hint).toBe('The standard desktop screen.');
  });

  it('declares the dual SDR face entry (skin code stays) but hides it in the shipped build', () => {
    const source = readCatalogue();
    const match = source.match(/const skinOptions[^=]*=\s*\[([\s\S]*?)\n\s*\];/);
    expect(match, 'expected to find the skinOptions array literal').not.toBeNull();
    expect(match![1]).toMatch(/\{\s*value:\s*'dual-sdr-face',\s*label:\s*'Dual SDR Face',\s*hintKey:\s*'[^']+'\s*\}/);
    // MOR-6565: Dual SDR Face is display-only, so the owner ordered it hidden
    // from the menu with the same development filter as sdr-test.
    expect(getLayoutOptions(false).map(option => option.value)).not.toContain('dual-sdr-face');
    expect(getLayoutOptions(true).map(option => option.value)).toContain('dual-sdr-face');
  });
});

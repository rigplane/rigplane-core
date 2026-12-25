import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { getLayoutOptions } from '$lib/local-extensions/host-ui';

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
    expect(match![1]).toMatch(/\{\s*value:\s*'peer-split',\s*label:\s*'LCD Peer Split'\s*\}/);
    // MOR-6575: the entry stays declared (skin code stays) but the shipped
    // build no longer offers it — the same development filter as sdr-test.
    expect(getLayoutOptions(false).map(option => option.value)).not.toContain('peer-split');
    expect(getLayoutOptions(true).map(option => option.value)).toContain('peer-split');
  });

  it.each([
    ['unified-instrument', 'LCD Unified Instrument'],
    ['panadapter-first', 'LCD Panadapter'],
  ])('lists production segmentline layout %s', (value, label) => {
    const source = readCatalogue();
    expect(source).toContain(`{ value: '${value}', label: '${label}' }`);
    // MOR-6575: declared but hidden in the shipped build, like sdr-test.
    expect(getLayoutOptions(false).map(option => option.value)).not.toContain(value);
    expect(getLayoutOptions(true).map(option => option.value)).toContain(value);
  });

  it('pins closed selector geometry independently of its longest option', () => {
    const source = readCatalogue();
    expect(source).toMatch(/\.skin-select\s*\{[^}]*box-sizing:\s*border-box;[^}]*inline-size:\s*128px;/s);
  });

  it('declares the dual SDR face entry (skin code stays) but hides it in the shipped build', () => {
    const source = readCatalogue();
    const match = source.match(/const skinOptions[^=]*=\s*\[([\s\S]*?)\n\s*\];/);
    expect(match, 'expected to find the skinOptions array literal').not.toBeNull();
    expect(match![1]).toMatch(/\{\s*value:\s*'dual-sdr-face',\s*label:\s*'Dual SDR Face'\s*\}/);
    // MOR-6565: Dual SDR Face is display-only, so the owner ordered it hidden
    // from the menu with the same development filter as sdr-test.
    expect(getLayoutOptions(false).map(option => option.value)).not.toContain('dual-sdr-face');
    expect(getLayoutOptions(true).map(option => option.value)).toContain('dual-sdr-face');
  });
});

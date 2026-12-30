/**
 * Layout preference — since MOR-1081 a thin façade over the single workspace
 * store (`presentation/workspace/store.svelte.ts`), which owns the selection,
 * its validation and its persistence.
 *
 * SINGLE WRITER (MOR-1081). This module no longer reads or writes
 * `rigplane-layout` / `rigplane-skin`. The legacy keys are neither written nor
 * deleted: MOR-1079's repository froze them at their migration-time value so
 * an older build can still READ them during the rollback window, while the
 * workspace object is the only thing this build writes. Reconciliation is
 * therefore "the workspace wins, once migrated" by construction — the legacy
 * keys are simply off the selection path.
 *
 * The layout-mode vocabulary (`LayoutMode`, `CanonicalLayoutMode`,
 * `normalizeLayoutMode`) moved to `presentation/layout-mode.ts` (MOR-2059):
 * it is pure and store-free, so a skin author now imports the real thing
 * instead of editing a file `skins/**` is eslint-banned from importing. This
 * module re-exports those names — it cannot be deleted, since
 * `lib/runtime/adapters/layout-mode-adapter.ts` is itself eslint-banned from
 * importing `presentation/**` directly and reaches the vocabulary only
 * through this shim.
 */
import {
  getWorkspace,
  setLayout as setWorkspaceLayout,
} from '../../presentation/workspace/store.svelte';
import { normalizeLayoutMode, type LayoutMode } from '../../presentation/layout-mode';
import { followFallbackChain } from '../../presentation/layouts/contract';
// Side-effect import, the same idiom `skins/registry.ts` uses for the same
// registry: it populates the layout manifests `followFallbackChain` resolves
// against. `presentation/**` declares no store/runtime dependency back into
// `lib/stores`, so this edge cannot cycle.
import '../../presentation/layouts/declarations';
import { isLayoutOffered } from '../local-extensions/host-ui';

export { normalizeLayoutMode, type LayoutMode, type CanonicalLayoutMode } from '../../presentation/layout-mode';

/**
 * Reactive: the workspace store's `$state` is the backing cell.
 *
 * MOR-6565 — the fallback for a saved or requested layout the shipped build
 * does not offer (a hidden layout): the declared
 * `fallbackLayoutId` chain is followed (MOR-6575: `followFallbackChain`,
 * next to `getLayout` in `presentation/layouts/contract.ts`) until a value
 * the shipped build offers — `peer-split`/`unified-instrument`/
 * `panadapter-first` therefore read as their manifest fallback
 * (`lcd-cockpit`), while `sdr-test`/`dual-sdr-face` (no fallback declared)
 * still read as AUTO.
 * The stored workspace value is untouched (the validator still accepts it),
 * so `getLayoutMode()` still returns it in a development build or with the
 * e2e opt-in.
 */
export function getLayoutMode(development = import.meta.env.DEV): LayoutMode {
  const stored = getWorkspace().layout;
  return (followFallbackChain(stored, (id) => isLayoutOffered(id, development)) as LayoutMode | null)
    ?? 'auto';
}

export function setLayoutMode(m: LayoutMode): void {
  setWorkspaceLayout(normalizeLayoutMode(m));
}

// useLcdLayout() removed — layout resolution now handled by skins/registry.ts resolveSkinId()

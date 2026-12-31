<script lang="ts">
  /**
   * MOR-1080 — workspace selection UI: layout / design language / theme,
   * the discard/repair notice, and a recoverable reset. Import/export is the
   * sibling `WorkspaceImportExport.svelte`, split out to keep this file
   * focused (design constraint: split import/export from selection).
   *
   * Enumerates ONLY the ids the workspace validator itself pins
   * (`WORKSPACE_LAYOUT_IDS` / `WORKSPACE_DESIGN_LANGUAGE_IDS` /
   * `WORKSPACE_THEME_IDS` from `contract.ts`, the MOR-1077 precedent) — never
   * a hand-rolled list, so a selectable id can never drift from what the
   * store accepts. Theme writes route through `theme-switcher.ts` (not the
   * store directly) so the DOM `data-theme` attribute stays in sync, exactly
   * like the existing `ThemePicker`.
   *
   * Reset is the safe override binding carry-forward 1 calls for: the ONLY
   * override offered for a latched forward-read-only notice is a full reset,
   * never a partial merge. It is recoverable (carry-forward 3) via an
   * in-memory snapshot restored through the store's existing typed setters —
   * no new persistence path.
   */
  import {
    dismissWorkspaceNotice, getWorkspace, getWorkspaceNotice, resetWorkspace, setDensity,
    setDesignLanguage, setLayout, setZoneOrder, setZoneVisibleSurfaces,
    type WorkspaceNoticeKind,
  } from '../../presentation/workspace/store.svelte';
  import {
    WORKSPACE_SKIN_DESIGN_LANGUAGES, WORKSPACE_LAYOUT_IDS, WORKSPACE_THEME_IDS,
    workspaceDesignLanguageForSkin,
    type WorkspaceDesignLanguageId, type WorkspaceDesignLanguageSkin, type WorkspaceLayoutId,
    type WorkspaceThemeId, type WorkspaceV1, type WorkspaceZoneId,
  } from '../../presentation/workspace/contract';
  import type { SemanticSurfaceName } from '../../presentation/layouts/contract';
  import type { SkinId } from '../../skins/registry';
  import { getAvailableThemes, setThemeUserChoice } from '../theme/theme-switcher';
  import { t } from '$lib/i18n';
  import { getLayoutOptions, resolveLayoutDisplay } from '$lib/local-extensions/host-ui';
  import { runtime } from '$lib/runtime';
  import UiSelect, { type UiSelectOption } from '../ui/UiSelect.svelte';
  import UiButton from '../ui/UiButton.svelte';
  import { getLayoutMode } from '$lib/stores/layout.svelte';
  // MOR-6667: labels and tooltips come from the shared catalogue — the same
  // source as the status-bar list and the extension API — never humanize()d
  // ids. Order follows WORKSPACE_LAYOUT_IDS (the validator's pin); a saved
  // 'auto' shows as the Standard entry and a saved two-receiver layout on a
  // one-receiver radio shows its manifest fallback (`resolveLayoutDisplay`)
  // while the stored value is untouched. Reactive so two-receiver entries
  // leave once capabilities arrive.
  const layoutOptions = $derived.by(() => {
    const offered = getLayoutOptions(undefined, runtime.caps);
    return WORKSPACE_LAYOUT_IDS.flatMap((id) => {
      const option = offered.find((entry) => entry.value === id);
      return option ? [option] : [];
    });
  });
  const displayedLayout = $derived(resolveLayoutDisplay(getLayoutMode(), undefined, runtime.caps));

  /** MOR-2215 variant B / MOR-2218: the operator switches only among the
   *  current skin's declared languages (the resolved skin, from RadioLayout). */
  let { skinId = 'desktop-v2' }: { skinId?: SkinId } = $props();

  const workspace = $derived(getWorkspace());
  const notice = $derived(getWorkspaceNotice());
  const themeNames = new Map(getAvailableThemes().map((th) => [th.id, th.name]));
  const declared = $derived(WORKSPACE_SKIN_DESIGN_LANGUAGES[skinId]);
  const language = $derived(workspaceDesignLanguageForSkin(workspace.designLanguageBySkin, skinId));

  let previous = $state<WorkspaceV1 | null>(null);

  function humanize(id: string): string {
    return id.replace(/-/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function noticeText(kind: WorkspaceNoticeKind): string {
    const key = {
      'forward-read-only': 'core.settings.workspace.noticeForwardReadOnly',
      repaired: 'core.settings.workspace.noticeRepaired',
      reset: 'core.settings.workspace.noticeReset',
      'version-discarded': 'core.settings.workspace.noticeVersionDiscarded',
      'persist-failed': 'core.settings.workspace.noticePersistFailed',
    } as const satisfies Record<WorkspaceNoticeKind, string>;
    return t(key[kind]);
  }

  // MOR-6325: option lists for the shared selects (same ids the store accepts).
  const layoutSelectOptions = $derived<UiSelectOption[]>(
    layoutOptions.map(({ value, label, hint }) => ({ value, label, title: hint })),
  );
  const languageOptions = $derived<UiSelectOption[]>(
    declared ? declared.supported.map((id) => ({ value: id, label: humanize(id) })) : [],
  );
  const themeOptions = $derived<UiSelectOption[]>(
    WORKSPACE_THEME_IDS.map((id) => ({ value: id, label: themeNames.get(id) ?? humanize(id) })),
  );

  function handleLayoutChange(value: string): void {
    setLayout(value as WorkspaceLayoutId);
  }
  function handleLanguageChange(value: string): void {
    setDesignLanguage(skinId as WorkspaceDesignLanguageSkin, value as WorkspaceDesignLanguageId);
  }
  function handleThemeChange(value: string): void {
    setThemeUserChoice(value as WorkspaceThemeId);
  }

  function handleReset(): void {
    previous = resetWorkspace();
  }

  /**
   * Undo, through the store's existing typed setters only — no raw-object
   * restore, so an undone value is re-validated exactly like any other edit.
   * Restores every field this surface exposes (layout/language/theme/density/
   * zones). `pinnedCommands` is deliberately untouched: MOR-1076 decision 7
   * keeps it a validated field with no UI consumer yet, and this surface
   * must stay one of the modules that pin does not name.
   */
  function handleUndo(): void {
    if (!previous) return;
    const prior = previous;
    setLayout(prior.layout);
    for (const [skin, id] of Object.entries(prior.designLanguageBySkin) as
      [WorkspaceDesignLanguageSkin, WorkspaceDesignLanguageId][]) setDesignLanguage(skin, id);
    setThemeUserChoice(prior.theme);
    setDensity(prior.density);
    for (const [zone, surfaces] of Object.entries(prior.visibleSurfaces) as
      [WorkspaceZoneId, readonly SemanticSurfaceName[]][]) {
      setZoneVisibleSurfaces(zone, surfaces);
    }
    for (const [zone, surfaces] of Object.entries(prior.zoneOrder) as
      [WorkspaceZoneId, readonly SemanticSurfaceName[]][]) {
      setZoneOrder(zone, surfaces);
    }
    previous = null;
  }
</script>

<div class="ws-panel" data-testid="workspace-settings-panel">
  {#if notice}
    <div class="ws-notice" role="status" data-testid="workspace-notice">
      <p>{noticeText(notice.kind)}</p>
      {#if notice.rejections.length > 0}
        <ul class="ws-rejections" data-testid="workspace-notice-rejections">
          {#each notice.rejections as r (r.field + r.reason)}
            <li>{r.field || '(document)'}: {r.reason}</li>
          {/each}
        </ul>
      {/if}
      <div class="ws-notice-actions">
        {#if notice.kind === 'forward-read-only'}
          <UiButton testid="workspace-override-reset" title={t('core.settings.workspace.overrideHint')} onclick={handleReset}>
            {#snippet children()}{t('core.settings.workspace.overrideButton')}{/snippet}
          </UiButton>
        {/if}
        <UiButton testid="workspace-notice-dismiss" onclick={dismissWorkspaceNotice}>
          {#snippet children()}{t('core.settings.workspace.dismissButton')}{/snippet}
        </UiButton>
      </div>
    </div>
  {/if}

  <div class="ws-row">
    <span class="ws-row-title" title={t('core.settings.workspace.layoutHint')}>{t('core.settings.workspace.layoutLabel')}</span>
    <div class="ws-control">
      <UiSelect
        ariaLabel={t('core.settings.workspace.layoutLabel')}
        title={t('core.settings.workspace.layoutHint')}
        options={layoutSelectOptions}
        value={displayedLayout}
        testid="workspace-layout-select"
        onchange={handleLayoutChange}
      />
    </div>
  </div>

  {#if declared}
    <div class="ws-row">
      <span class="ws-row-title" title={t('core.settings.workspace.designLanguageHint')}>{t('core.settings.workspace.designLanguageLabel')}</span>
      <div class="ws-control">
        <UiSelect
          ariaLabel={t('core.settings.workspace.designLanguageLabel')}
          title={t('core.settings.workspace.designLanguageHint')}
          options={languageOptions}
          value={language}
          testid="workspace-language-select"
          onchange={handleLanguageChange}
        />
      </div>
    </div>
  {/if}

  <div class="ws-row">
    <span class="ws-row-title" title={t('core.settings.workspace.themeHint')}>{t('core.settings.workspace.themeLabel')}</span>
    <div class="ws-control">
      <UiSelect
        ariaLabel={t('core.settings.workspace.themeLabel')}
        title={t('core.settings.workspace.themeHint')}
        options={themeOptions}
        value={workspace.theme}
        testid="workspace-theme-select"
        onchange={handleThemeChange}
      />
    </div>
  </div>

  <div class="ws-actions">
    <UiButton testid="workspace-reset-button" title={t('core.settings.workspace.resetHint')} onclick={handleReset}>
      {#snippet children()}{t('core.settings.workspace.resetButton')}{/snippet}
    </UiButton>
    {#if previous}
      <UiButton testid="workspace-undo-button" onclick={handleUndo}>
        {#snippet children()}{t('core.settings.workspace.undoButton')}{/snippet}
      </UiButton>
    {/if}
  </div>
</div>

<style>
  /* MOR-6325: rows of the dialog card — title on the left, the control in one
     fixed column on the right, separated by lines; button rows and notices
     are padded blocks. */
  .ws-panel {
    min-width: 0;
    font-size: 14px;
    color: var(--ui-text);
  }
  .ws-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(200px, 38%);
    gap: 4px 16px;
    align-items: center;
    min-width: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }
  .ws-row-title {
    min-width: 0;
    font-size: 16px;
    font-weight: 650;
    overflow-wrap: anywhere;
  }
  .ws-control {
    min-width: 0;
  }
  .ws-actions {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }
  .ws-notice {
    margin: 13px 18px 0;
    border: 1px solid var(--ui-danger);
    border-radius: var(--ui-radius);
    padding: 8px;
    font-size: 14px;
  }
  .ws-notice p {
    margin: 0 0 6px 0;
  }
  .ws-rejections {
    margin: 0 0 6px 0;
    padding-left: 16px;
    font-size: 13px;
    color: var(--ui-text-soft);
  }
  .ws-notice-actions {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
  }

  @container settings-page (max-width: 600px) {
    .ws-row {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>

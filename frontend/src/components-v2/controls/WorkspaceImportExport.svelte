<script lang="ts">
  /**
   * MOR-1080 — workspace import/export, split out of `WorkspaceSettingsPanel`
   * to keep each file focused (design constraint: split import/export from
   * selection when necessary).
   *
   * Import goes through `importWorkspace` (contract.ts's `readWorkspaceJson`
   * under the hood) ONLY — never a hand-rolled check (carry-forward 4). Any
   * rejection, including a lossy forward-read, commits nothing and is shown
   * with its typed field + reason, not a generic "invalid file". Export uses
   * `exportWorkspace` (`serializeWorkspace` verbatim) — versioned by
   * construction, no extra fields (carry-forward 5).
   *
   * MOR-6325 — the shared window elements: the browser's own file control is
   * replaced by our button with a translated label and the chosen file name
   * beside it (build point 5).
   */
  import { exportWorkspace, importWorkspace } from '../../presentation/workspace/store.svelte';
  import type { WorkspaceRejection } from '../../presentation/workspace/contract';
  import { t } from '$lib/i18n';
  import UiButton from '../ui/UiButton.svelte';
  import UiTextField from '../ui/UiTextField.svelte';

  const uid = $props.id();

  let pasteText = $state('');
  let rejections = $state<readonly WorkspaceRejection[] | null>(null);
  /** The file picked through our button; the native control stays hidden. */
  let fileName = $state('');
  let fileInput: HTMLInputElement | undefined = $state();

  function runImport(text: string): void {
    const result = importWorkspace(text);
    const rejected = result.outcome === 'version-discarded' || result.rejections.length > 0;
    rejections = rejected ? result.rejections : null;
    if (!rejected) pasteText = '';
  }

  function handlePasteImport(): void {
    if (pasteText.trim() === '') return;
    runImport(pasteText);
  }

  function handleFileChange(ev: Event): void {
    const input = ev.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = '';
    if (!file) return;
    fileName = file.name;
    const reader = new FileReader();
    reader.onload = () => runImport(String(reader.result ?? ''));
    reader.readAsText(file);
  }

  function handleExport(): void {
    const blob = new Blob([JSON.stringify(exportWorkspace(), null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'rigplane-workspace.json';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }
</script>

<div class="ws-io" data-testid="workspace-import-export">
  <div class="ws-io-actions">
    <UiButton testid="workspace-export-button" title={t('core.settings.workspace.exportHint')} onclick={handleExport}>
      {#snippet children()}{t('core.settings.workspace.exportButton')}{/snippet}
    </UiButton>
  </div>

  <div class="ws-io-row">
    <span class="ws-io-title" title={t('core.settings.workspace.importFileHint')}>{t('core.settings.workspace.importFileLabel')}</span>
    <div class="ws-io-control">
      <div class="ws-io-file-row">
        <UiButton testid="workspace-import-file-button" title={t('core.settings.workspace.importFileHint')} onclick={() => fileInput?.click()}>
          {#snippet children()}{t('core.settings.workspace.importFileButton')}{/snippet}
        </UiButton>
        {#if fileName !== ''}
          <UiTextField
            value={fileName}
            ariaLabel={t('core.settings.workspace.importFileLabel')}
            disabled
            testid="workspace-import-file-name"
          />
        {/if}
        <input
          type="file"
          accept="application/json,.json"
          onchange={handleFileChange}
          data-testid="workspace-import-file"
          bind:this={fileInput}
          hidden
        />
      </div>
    </div>
  </div>

  <div class="ws-io-full">
    <!-- MOR-6325 review: the caption labels the paste box, so the textarea
         keeps its accessible name without repeating visible text. -->
    <label class="ws-io-title" for={`${uid}-workspace-paste`}>{t('core.settings.workspace.importPasteLabel')}</label>
    <textarea class="ui-focus-ring" id={`${uid}-workspace-paste`} rows="4" bind:value={pasteText} data-testid="workspace-import-textarea"></textarea>
    <div class="ws-io-import-button">
      <UiButton testid="workspace-import-button" onclick={handlePasteImport}>
        {#snippet children()}{t('core.settings.workspace.importButton')}{/snippet}
      </UiButton>
    </div>
  </div>

  {#if rejections}
    <div class="ws-io-full" role="alert" data-testid="workspace-import-rejected">
      <div class="ws-io-rejected">
        <p class="ws-io-rejected-title">{t('core.settings.workspace.importRejectedTitle')}</p>
        <ul class="ws-io-rejected-list">
          {#each rejections as r (r.field + r.reason)}
            <li>{r.field || '(document)'}: {r.reason}</li>
          {/each}
        </ul>
      </div>
    </div>
  {/if}
</div>

<style>
  /* MOR-6325: blocks of the dialog card, separated by lines — button rows,
     the import-from-file row, the full-width paste box. */
  .ws-io {
    min-width: 0;
    font-size: 14px;
    color: var(--ui-text);
  }
  .ws-io-title {
    min-width: 0;
    font-size: 16px;
    font-weight: 650;
    overflow-wrap: anywhere;
  }
  .ws-io-actions {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }
  .ws-io-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(200px, 38%);
    gap: 4px 16px;
    align-items: center;
    min-width: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }
  .ws-io-control {
    min-width: 0;
  }
  .ws-io-file-row {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }
  .ws-io-file-row :global(.ui-text-field) {
    flex: 1;
    min-width: 0;
  }
  .ws-io-full {
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-width: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }
  .ws-io-import-button {
    display: flex;
  }
  .ws-io textarea {
    box-sizing: border-box;
    width: 100%;
    min-width: 0;
    padding: 6px 10px;
    border: 1px solid var(--ui-line);
    border-radius: var(--ui-radius);
    background: var(--ui-field);
    color: var(--ui-text);
    font: inherit;
    font-size: 14px;
    resize: vertical;
  }
  .ws-io-rejected {
    border: 1px solid var(--ui-danger);
    border-radius: var(--ui-radius);
    padding: 8px;
    font-size: 14px;
  }
  .ws-io-rejected-title {
    margin: 0 0 6px 0;
    font-size: 14px;
    font-weight: 650;
  }
  .ws-io-rejected-list {
    margin: 0;
    padding-left: 16px;
    font-size: 13px;
    color: var(--ui-text-soft);
  }

  @container settings-page (max-width: 600px) {
    .ws-io-row {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>

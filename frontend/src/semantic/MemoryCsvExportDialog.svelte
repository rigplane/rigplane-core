<!--
  MOR-3647: CSV export of the channels the Memory window shows. What the file
  cannot carry is named before anything is saved.
-->
<script lang="ts">
  import { t } from '$lib/i18n';
  import type { MemoryEntryDto } from '../lib/types/memory-list';
  import UiButton from '../components-v2/ui/UiButton.svelte';
  import UiDialog from '../components-v2/ui/UiDialog.svelte';
  import { csvChannels, csvFileName, planCsvExport } from './memory-csv-export';
  import type { MemoryRow } from './memory-window-model';

  interface Props {
    /** The rows the window shows now (place, group and search applied). */
    shown: readonly MemoryRow[];
    /** The radio's records behind the rows; null for the "In RigPlane" list. */
    entries: readonly MemoryEntryDto[] | null;
    /** Names the file: the radio model, or null for the list. */
    radioName: string | null;
    /** The radio's list is still being read, or a part of it failed. */
    partial: boolean;
    onClose: () => void;
  }

  let { shown, entries, radioName, partial, onClose }: Props = $props();

  let plan = $derived.by(() => {
    const { channels, unreadable } = csvChannels(shown, entries);
    return planCsvExport(channels, unreadable);
  });
  let pairs = $derived(plan.modePairs.map((pair) => t('core.memory.csv.modePair', pair)).join(', '));
  let file = $derived(csvFileName(radioName ?? 'channels'));
  let notice = $state<string | null>(null);

  function save(): void {
    try {
      const url = URL.createObjectURL(new Blob([plan.csv], { type: 'text/csv;charset=utf-8' }));
      const link = document.createElement('a');
      link.href = url;
      link.download = file;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1_000);
      // The page cannot see whether the file arrived (an embedded web view may
      // refuse downloads), so the notice names the other way out.
      notice = t('core.memory.csv.saveStarted', { file });
    } catch {
      notice = t('core.memory.csv.saveFailed');
    }
  }

  async function copy(): Promise<void> {
    try {
      await navigator.clipboard.writeText(plan.csv);
      notice = t('core.memory.csv.copied');
    } catch {
      notice = t('core.memory.csv.copyFailed');
    }
  }
</script>

<UiDialog open title={t('core.memory.csv.exportTitle')} {onClose}>
  {#snippet children()}
    <div class="mc-body">
      <p data-testid="mc-export-count">{t('core.memory.csv.exportCount', { count: plan.count })}</p>
      {#if partial}<p class="mc-warn">{t('core.memory.csv.exportPartial')}</p>{/if}
      {#if plan.losses.length > 0}
        <div data-testid="mc-export-losses">
          <p>{t('core.memory.csv.exportLost')}</p>
          <ul>
            {#each plan.losses as loss (loss.kind)}
              <li>{t(`core.memory.csv.loss.${loss.kind}`, { count: loss.count, pairs })}</li>
            {/each}
          </ul>
        </div>
      {/if}
      {#if notice !== null}<p role="status" data-testid="mc-export-notice">{notice}</p>{/if}
    </div>
  {/snippet}
  {#snippet footer()}
    <UiButton testid="mc-export-close" onclick={onClose}>
      {#snippet children()}{t('common.action.close')}{/snippet}
    </UiButton>
    <UiButton testid="mc-export-copy" disabled={plan.count === 0} onclick={() => void copy()}>
      {#snippet children()}{t('core.memory.csv.copy')}{/snippet}
    </UiButton>
    <UiButton variant="primary" testid="mc-export-save" disabled={plan.count === 0} onclick={save}>
      {#snippet children()}{t('core.memory.csv.save')}{/snippet}
    </UiButton>
  {/snippet}
</UiDialog>

<style>
  .mc-body {
    display: grid;
    gap: var(--ui-gap);
  }

  .mc-body p {
    margin: 0;
  }

  .mc-body ul {
    margin: 6px 0 0;
    padding-left: 20px;
  }

  .mc-warn {
    color: var(--ui-danger);
  }
</style>

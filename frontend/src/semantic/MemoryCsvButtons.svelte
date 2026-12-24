<!--
  MOR-3647 / MOR-3649: the CSV buttons of the Memory window's toolbar. Import
  belongs to the "In RigPlane" list only: nothing here writes into a radio.
-->
<script lang="ts">
  import { t } from '$lib/i18n';
  import UiButton from '../components-v2/ui/UiButton.svelte';

  interface Props {
    /** The "In RigPlane" list is shown: it can take an import. */
    canImport: boolean;
    /** Channels are shown that a file could carry. */
    canExport: boolean;
    open: 'import' | 'export' | null;
  }

  let { canImport, canExport, open = $bindable() }: Props = $props();
</script>

<div class="mc-buttons">
  {#if canImport}
    <UiButton
      testid="mc-import-open"
      title={t('core.memory.csv.importTooltip')}
      haspopupDialog
      expanded={open === 'import'}
      onclick={() => { open = 'import'; }}
    >{#snippet children()}{t('core.memory.csv.import')}{/snippet}</UiButton>
  {/if}
  <UiButton
    testid="mc-export-open"
    disabled={!canExport}
    title={canExport ? t('core.memory.csv.exportTooltip') : t('core.memory.csv.exportNothing')}
    haspopupDialog
    expanded={open === 'export'}
    onclick={() => { open = 'export'; }}
  >{#snippet children()}{t('core.memory.csv.export')}{/snippet}</UiButton>
</div>

<style>
  .mc-buttons {
    display: flex;
    gap: var(--ui-gap);
    flex: none;
  }

  /* The window is the query container; on the phone the pair takes one row. */
  @container (max-width: 710px) {
    .mc-buttons {
      width: 100%;
    }

    .mc-buttons > :global(.ui-button) {
      flex: 1;
    }
  }
</style>

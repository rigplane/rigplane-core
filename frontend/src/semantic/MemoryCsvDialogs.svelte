<!--
  MOR-3647 / MOR-3649: the CSV dialogs of the Memory window, one mount point.
  They live outside the window's section, like its other dialogs: the window's
  keyboard map must never see their keys.
-->
<script lang="ts">
  import type { MemoryEntryDto } from '../lib/types/memory-list';
  import MemoryCsvExportDialog from './MemoryCsvExportDialog.svelte';
  import MemoryCsvImportDialog from './MemoryCsvImportDialog.svelte';
  import type { MemoryEntry } from './memory-channels';
  import type { MemoryRow } from './memory-window-model';

  interface Props {
    open: 'import' | 'export' | null;
    shown: readonly MemoryRow[];
    entries: readonly MemoryEntryDto[] | null;
    radioName: string | null;
    partial: boolean;
    /** The connected radio's modes; none without a radio. */
    modes?: readonly string[];
    onImported: (channels: Map<number, MemoryEntry>) => void;
  }

  let { open = $bindable(), shown, entries, radioName, partial, modes = [], onImported }: Props = $props();
  const close = (): void => { open = null; };
</script>

{#if open === 'import'}
  <MemoryCsvImportDialog {modes} {onImported} onClose={close} />
{:else if open === 'export'}
  <MemoryCsvExportDialog {shown} {entries} {radioName} {partial} onClose={close} />
{/if}

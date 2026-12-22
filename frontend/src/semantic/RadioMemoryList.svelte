<!--
  The radio's own stored memory channels, read-only (MOR-3627).

  Presentation only: the list, its status and the recall callback arrive as
  props. Recall is an explicit click and changes what the radio is set to; this
  component never writes to the radio's memory.
-->
<script module lang="ts">
  import type { MemoryEntryDto } from '../lib/types/memory-list';

  export interface RadioMemoryListProps {
    status: 'idle' | 'loading' | 'ready' | 'error';
    error: string | null;
    entries: readonly MemoryEntryDto[];
    group: number | null;
    groups: { first: number; last: number } | null;
    recall: boolean;
    hasMore?: boolean;
    onGroupChange?: (group: number) => void;
    onReload?: () => void;
    onLoadMore?: () => void;
    /** MOR-6150: `false` = refused to send; a promise = the server's answer. */
    onRecall?: (group: number, channel: number) => false | Promise<boolean>;
  }
</script>

<script lang="ts">
  import { t, tPlural } from '$lib/i18n';
  import { formatFrequencyString } from '../components-v2/display/frequency-format';
  import { formatShift, formatTone } from './memory-list-format';

  let { status, error, entries, group, groups, recall, hasMore = false, onGroupChange, onReload, onLoadMore, onRecall }: RadioMemoryListProps = $props();

  let stored = $derived(entries.filter((entry) => !entry.empty));
  let hasGroups = $derived(groups !== null && groups.last > groups.first);
  /** MOR-6150: the last recall the server accepted, by group AND channel —
   *  group 07 channel 04 and group 02 channel 04 are different memories. */
  let recalled = $state<{ group: number; channel: number } | null>(null);
  /** MOR-6150: every click takes the next number; a late outcome lands only
   *  while no later click was already accepted. */
  let recallToken = 0;
  let acceptedToken = 0;

  function isRecalled(entry: MemoryEntryDto): boolean {
    return recalled !== null && recalled.group === entry.group && recalled.channel === entry.channel;
  }

  function recallEntry(entry: MemoryEntryDto): void {
    const outcome = onRecall?.(entry.group, entry.channel);
    // `false`/absent: nothing was sent — the highlight must not move.
    if (!outcome) return;
    // MOR-6150: the highlight follows the server's answer, not the click.
    // A refusal leaves the previous selection untouched; an acceptance moves
    // it unless a later recall was already accepted (the radio is on that
    // one now).
    const token = ++recallToken;
    void outcome.then((accepted) => {
      if (!accepted || token <= acceptedToken) return;
      acceptedToken = token;
      recalled = { group: entry.group, channel: entry.channel };
    });
  }
</script>

<section class="radio-memories" data-testid="radio-memories" aria-label={t('core.memory.radioMemoriesLabel')}>
  <div class="radio-memories-toolbar">
    <strong>{t('core.memory.radioMemories')}</strong>
    {#if hasGroups && group !== null && groups}
      <label>
        {t('core.memory.group')}
        <input
          type="number" min={groups.first} max={groups.last} value={group}
          data-testid="radio-memories-group"
          onchange={(e) => onGroupChange?.(Number(e.currentTarget.value))}
        />
      </label>
    {/if}
    <button type="button" data-testid="radio-memories-reload" onclick={() => onReload?.()} disabled={status === 'loading'}>
      {t('core.memory.reload')}
    </button>
    {#if hasMore}
      <button type="button" data-testid="radio-memories-more" onclick={() => onLoadMore?.()} disabled={status === 'loading'}>
        {t('core.memory.loadMore')}
      </button>
    {/if}
    <span data-testid="radio-memories-status" data-status={status}>
      {#if status === 'loading'}{t('core.memory.reading', { count: stored.length })}{:else if status === 'error'}{error}{:else if status === 'ready'}{tPlural('core.memory.storedCount', stored.length)}{/if}
    </span>
  </div>
  <div class="radio-memories-list" role="list">
    {#each stored as entry (`${entry.group}/${entry.channel}`)}
      <div
        class="radio-memory-row" class:selected={isRecalled(entry)} role="listitem"
        data-testid={`radio-memory-${entry.channel}`}
      >
        <span class="rm-channel">{String(entry.channel).padStart(2, '0')}</span>
        <span class="rm-name">{entry.name}</span>
        <span class="rm-freq">{entry.frequencyHz === undefined ? '' : formatFrequencyString(entry.frequencyHz)}</span>
        <span class="rm-mode">{entry.mode}{entry.dataMode ? ' DATA' : ''}</span>
        <span class="rm-shift">{formatShift(entry)}</span>
        <span class="rm-tone">{formatTone(entry)}</span>
        <button
          type="button" class="rm-recall" title={t('core.memory.recallOnRadio')}
          data-testid={`radio-memory-${entry.channel}-recall`}
          disabled={!recall || !onRecall}
          onclick={() => recallEntry(entry)}
        >
          {t('core.memory.recall')}
        </button>
      </div>
    {/each}
  </div>
</section>

<style>
  /* Structure only — a design language owns colour (MOR-977, forced-colors).
     The memory rail is narrow (208-228px): rows and the toolbar wrap so Recall
     and the controls stay visible, and a long list scrolls inside the panel. */
  .radio-memories { display: flex; flex-direction: column; gap: 0.25rem; min-width: 0; }
  .radio-memories-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 0.25rem 0.5rem; }
  .radio-memories-list { display: flex; flex-direction: column; max-height: 24rem; overflow-y: auto; }
  /* MOR-6150: every row keeps 4px of left room, so the selected bar replaces
     part of it without moving the row's content. */
  .radio-memory-row { display: flex; flex-wrap: wrap; align-items: center; gap: 0.125rem 0.375rem; font-variant-numeric: tabular-nums; padding-left: 4px; }
  /* MOR-6150: the recalled row takes the selected look of the other memory
     list (`MemoryPanel.svelte`) — its own declarations, no new colour. */
  .radio-memory-row.selected { background: rgba(0, 212, 255, 0.08); border-left: 2px solid var(--v2-accent-cyan, #00d4ff); padding-left: 2px; }
  .rm-name { min-width: 8ch; overflow-wrap: anywhere; }
  .rm-recall { margin-left: auto; }
  button:disabled { cursor: not-allowed; }
</style>

<!--
  Quick pick (MOR-6204): favourites, recent channels and a search over every
  known channel, one click to tune. The picture approved on 2026-12-22.
-->
<script lang="ts">
  import { t } from '$lib/i18n';
  import UiButton from '../components-v2/ui/UiButton.svelte';
  import UiDialog from '../components-v2/ui/UiDialog.svelte';
  import UiTextField from '../components-v2/ui/UiTextField.svelte';
  import { formatFrequencyText, type MemoryRow, rowMatches } from './memory-window-model';
  import {
    forRadio, itemFromRow, loadQuickPick, noteRecent, sameSlot, saveQuickPick, toggleFavourite,
    type QuickPickItem,
  } from './memory-quick-pick';

  interface Props {
    /** The connected radio's name; null when it has no channels to offer. */
    radio: string | null;
    /** The radio's rows read so far, and the "In RigPlane" rows. */
    radioRows: readonly MemoryRow[];
    localRows: readonly MemoryRow[];
    disabledReason?: string;
    /** Tunes; false when the command was not accepted. */
    onTune: (item: QuickPickItem) => boolean;
    onAllChannels: () => void;
    onClose: () => void;
  }

  let { radio, radioRows, localRows, disabledReason, onTune, onAllChannels, onClose }: Props = $props();

  const MAX_FOUND = 50;
  let picks = $state.raw(loadQuickPick());
  let query = $state('');

  let known = $derived([
    ...radioRows.filter((row) => row.tunable).map((row) => ({ row, item: itemFromRow(row, radio) })),
    ...localRows.map((row) => ({ row, item: itemFromRow(row, null) })),
  ].filter((entry): entry is { row: MemoryRow; item: QuickPickItem } => entry.item !== null));

  /** A channel renamed or retuned since it was picked shows what it holds now. */
  const fresh = (item: QuickPickItem): QuickPickItem =>
    known.find((entry) => sameSlot(entry.item, item))?.item ?? item;

  let sections = $derived.by(() => {
    if (query.trim() !== '') {
      return [{ id: 'found', title: null, items: known.filter(({ row }) => rowMatches(row, query))
        .slice(0, MAX_FOUND).map(({ item }) => item) }];
    }
    const favourites = forRadio(picks.favourites, radio).map(fresh);
    const recent = forRadio(picks.recent, radio).map(fresh)
      .filter((item) => !favourites.some((favourite) => sameSlot(favourite, item)));
    return [
      { id: 'favourites', title: t('core.memory.quick.favourites'), items: favourites },
      { id: 'recent', title: t('core.memory.quick.recent'), items: recent },
    ].filter((section) => section.items.length > 0);
  });
  let isEmpty = $derived(sections.every((section) => section.items.length === 0));

  const isFavourite = (item: QuickPickItem): boolean => picks.favourites.some((other) => sameSlot(other, item));

  function star(item: QuickPickItem): void {
    // Loaded again first: another tab may have written the list since.
    picks = toggleFavourite(loadQuickPick(), item);
    saveQuickPick(picks);
  }

  function tune(item: QuickPickItem): void {
    if (disabledReason !== undefined || !onTune(item)) return;
    saveQuickPick(noteRecent(loadQuickPick(), item));
    onClose();
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key !== 'Enter' || event.isComposing || event.repeat) return;
    if (!(event.target instanceof HTMLInputElement)) return;
    const first = sections[0]?.items[0];
    if (first !== undefined) tune(first);
  }
</script>

<div class="mq-host">
<UiDialog open title={t('core.memory.quick.title')} {onClose}>
  {#snippet children()}
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div class="mq-body" data-testid="memory-quick-pick" onkeydown={handleKeydown}>
      <UiTextField
        bind:value={query} search clearable
        ariaLabel={t('core.memory.window.search')}
        placeholder={t('core.memory.window.searchPlaceholder')}
      />
      {#if isEmpty}
        <p class="mq-empty" data-testid="mq-empty">
          {t(query.trim() === '' ? 'core.memory.quick.empty' : 'core.memory.window.noMatches')}
        </p>
      {/if}
      {#each sections as section (section.id)}
        <section data-testid="mq-{section.id}">
          {#if section.title !== null}<h2>{section.title}</h2>{/if}
          {#each section.items as item (`${item.radio ?? ''}/${item.group}/${item.channel}`)}
            <div class="mq-row">
              <button
                type="button"
                class="mq-tune ui-focus-ring"
                data-testid="mq-tune"
                aria-disabled={disabledReason !== undefined ? 'true' : undefined}
                title={disabledReason ?? t('core.memory.window.tune')}
                onclick={() => tune(item)}
              >
                <span class="mq-number">{String(item.channel).padStart(2, '0')}</span>
                <span class="mq-name">{item.name}</span>
                <span class="mq-frequency">{formatFrequencyText(item.frequencyHz)}</span>
                <span class="mq-mode">{item.mode}</span>
              </button>
              <button
                type="button"
                class="mq-star ui-focus-ring"
                class:is-on={isFavourite(item)}
                data-testid="mq-star"
                aria-pressed={isFavourite(item)}
                aria-label={t(isFavourite(item) ? 'core.memory.quick.removeFavourite' : 'core.memory.quick.addFavourite')}
                title={t(isFavourite(item) ? 'core.memory.quick.removeFavourite' : 'core.memory.quick.addFavourite')}
                onclick={() => star(item)}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3l2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.6l6.2-.9z" /></svg>
              </button>
            </div>
          {/each}
        </section>
      {/each}
    </div>
  {/snippet}
  {#snippet footer()}
    <UiButton testid="mq-all" onclick={onAllChannels}>
      {#snippet children()}{t('core.memory.window.allChannels')}{/snippet}
    </UiButton>
  {/snippet}
</UiDialog>
</div>

<style>
  .mq-host {
    display: contents;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
  }

  .mq-body {
    display: grid;
    gap: var(--ui-gap-section);
  }

  h2 {
    margin: 0 0 4px;
    color: var(--ui-text-soft);
    font-size: 13px;
  }

  .mq-row {
    display: flex;
    align-items: center;
    border-bottom: 1px solid var(--ui-line-thin);
  }

  .mq-tune {
    display: grid;
    grid-template-columns: 28px minmax(0, 1fr) auto 48px;
    flex: 1;
    gap: var(--ui-gap);
    align-items: center;
    min-width: 0;
    min-height: var(--ui-control-height);
    padding: 0 4px;
    border: 0;
    background: none;
    color: var(--ui-text);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }

  .mq-tune:hover {
    background: var(--ui-hover);
  }

  .mq-tune[aria-disabled='true'] {
    opacity: 0.5;
    cursor: default;
  }

  .mq-number,
  .mq-mode {
    color: var(--ui-text-soft);
  }

  .mq-name {
    overflow: hidden;
    font-weight: 600;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .mq-frequency {
    font-variant-numeric: tabular-nums;
  }

  .mq-star {
    display: grid;
    place-items: center;
    width: var(--ui-icon-button);
    height: var(--ui-control-height);
    border: 0;
    background: none;
    cursor: pointer;
  }

  .mq-star svg {
    width: 16px;
    height: 16px;
    fill: none;
    stroke: var(--ui-text-soft);
    stroke-width: 1.6;
  }

  .mq-star.is-on svg {
    fill: var(--ui-accent);
    stroke: var(--ui-accent);
  }

  .mq-empty {
    margin: 0;
    color: var(--ui-text-soft);
    font-size: 14px;
  }
</style>

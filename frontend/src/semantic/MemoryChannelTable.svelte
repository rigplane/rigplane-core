<!--
  The channel table of the new Memory window (MOR-6203): sticky sortable
  columns on the desktop, two lines per channel on the phone (container
  queries — the window is the query container, so the layout follows the
  window, not the screen). Presentation only: rows, columns and the observed
  key arrive as props; a click on a tunable row reports it through `onTune`.
  Colour comes from the shared `--ui-*` window tokens, structure lives here.
-->
<script module lang="ts">
  import type { MemoryColumnId, MemoryRow } from './memory-window-model';

  export interface MemoryChannelTableProps {
    rows: readonly MemoryRow[];
    columns: readonly MemoryColumnId[];
    sort: MemoryColumnId;
    dir: 1 | -1;
    /** Key of the row the radio's observed state reports; the only RX mark. */
    rxKey: string | null;
    groupLabel: (group: number) => string;
    /** The group column's name: groups, or the bands of a band-addressed radio. */
    groupHeading: string;
    onSort: (column: MemoryColumnId) => void;
    onTune: (row: MemoryRow) => void;
    tuneDisabledReason?: string;
    /**
     * MOR-6204: row actions of the local catalogue (rename / delete). Both
     * or neither — a place without them renders no action cell at all. The
     * radio place never passes them: its channels are the radio's own.
     */
    onRename?: (row: MemoryRow) => void;
    onDelete?: (row: MemoryRow) => void;
    /**
     * MOR-6205: Clear a radio channel (the radio place only) — stored and
     * unreadable rows alike get the same trash button. Never combined with
     * rename/delete — those belong to the local catalogue.
     */
    onClear?: (row: MemoryRow) => void;
    /**
     * MOR-6205: why Clear is unavailable (a lost connection) — the buttons
     * render visibly off, never silently dead.
     */
    clearDisabledReason?: string;
  }
</script>

<script lang="ts">
  import { t } from '$lib/i18n';
  import UiButton from '../components-v2/ui/UiButton.svelte';

  let { rows, columns, sort, dir, rxKey, groupLabel, groupHeading, onSort, onTune, tuneDisabledReason, onRename, onDelete, onClear, clearDisabledReason }: MemoryChannelTableProps = $props();

  const COL_WIDTH: Record<MemoryColumnId, string> = {
    number: '3.75rem',
    name: 'minmax(9rem, 1fr)',
    frequency: '8.5rem',
    mode: '4.5rem',
    tone: '5.5rem',
    shift: '5.5rem',
    group: '6.5rem',
  };

  const COL_LABEL: Record<Exclude<MemoryColumnId, 'group'>, string> = {
    number: 'core.memory.window.column.number',
    name: 'core.memory.window.column.name',
    frequency: 'core.memory.window.column.frequency',
    mode: 'core.memory.window.column.mode',
    tone: 'core.memory.window.column.tone',
    shift: 'core.memory.window.column.shift',
  };

  const heading = (column: MemoryColumnId): string =>
    column === 'group' ? groupHeading : t(COL_LABEL[column]);

  let template = $derived(columns.map((column) => COL_WIDTH[column]).join(' '));
  let hasActions = $derived((onRename !== undefined && onDelete !== undefined) || onClear !== undefined);
  let clearDisabled = $derived(clearDisabledReason !== undefined);

  function label(row: MemoryRow): string {
    // One spoken description per row, the picture's aria-label shape.
    return [
      t('core.memory.window.tune'),
      groupLabel(row.group),
      String(row.channel).padStart(2, '0'),
      row.name,
      row.frequencyText,
      row.mode,
      row.tone,
      row.shift,
    ].filter(Boolean).join(' ');
  }
</script>

<div class="mw-table" role="table" aria-label={t('core.memory.open')}>
  <div class="mw-head" role="row" class:has-actions={hasActions} style:--mw-cols={template}>
    {#each columns as column (column)}
      <button
        type="button"
        class="mw-col mw-col-{column} ui-focus-ring"
        role="columnheader"
        aria-sort={sort === column ? (dir === 1 ? 'ascending' : 'descending') : undefined}
        data-testid="mw-sort-{column}"
        title={t('core.memory.window.sortBy', { column: heading(column) })}
        onclick={() => onSort(column)}
      >
        {heading(column)}
        {#if sort === column}
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d={dir === 1 ? 'M6 14l6-6 6 6' : 'M6 10l6 6 6-6'} />
          </svg>
        {/if}
      </button>
    {/each}
    {#if hasActions}
      <!-- MOR-6204: the header keeps the same trailing space the row actions
           take, so every column header sits over its own column. A plain
           span, never a button — the row actions are the only controls. -->
      <span class="mw-head-space" aria-hidden="true" data-testid="mw-head-space"></span>
    {/if}
  </div>
  <div class="mw-rows" role="rowgroup">
    {#each rows as row (row.key)}
      {@const observed = row.key === rxKey}
      {#if row.status === 'unreadable'}
        <!-- A slot the radio answered but whose record cannot be decoded:
             it keeps its place in channel order and never tunes (no tune
             face), but where the radio has Clear it carries the same trash
             button in the same actions column as the stored rows. -->
        <div class="mw-line" class:has-actions={hasActions} role="row" data-testid="mw-row-{row.key}">
          <div class="mw-face is-unreadable" style:--mw-cols={template}>
            <span class="mw-num">{String(row.channel).padStart(2, '0')}</span>
            <span class="mw-name">{t('core.memory.window.unreadable')}</span>
          </div>
          {#if onClear !== undefined}
            <span class="mw-actions">
              <UiButton
                icon
                label={t('core.memory.window.clear')}
                title={clearDisabledReason ?? t('core.memory.window.clear')}
                testid="mw-clear-{row.key}"
                disabled={clearDisabled}
                onclick={() => onClear?.(row)}
              >
                {#snippet children()}<svg viewBox="0 0 24 24" aria-hidden="true" class="mw-action-icon"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6" /></svg>{/snippet}
              </UiButton>
            </span>
          {/if}
        </div>
      {:else}
        <div class="mw-line" class:is-observed={observed} class:has-actions={hasActions} role="row" data-testid="mw-row-{row.key}">
          <button
            type="button"
            class="mw-face ui-focus-ring"
            style:--mw-cols={template}
            disabled={!row.tunable}
            aria-disabled={tuneDisabledReason !== undefined ? 'true' : undefined}
            aria-label={label(row)}
            title={tuneDisabledReason ?? (row.tunable ? label(row) : t('core.memory.window.readOnly'))}
            aria-current={observed ? 'true' : undefined}
            data-mw-row
            onclick={() => { if (row.tunable && tuneDisabledReason === undefined) onTune(row); }}
          >
            <span class="mw-num">
              {#if observed}
                <svg class="mw-speaker" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M3 9h4l5-4v14l-5-4H3zM16 8q4 4 0 8M19 5q7 7 0 14" />
                </svg>
              {/if}
              {String(row.channel).padStart(2, '0')}
            </span>
            <span class="mw-name">
              {row.name}
              {#if observed}<em class="mw-rx">RX</em>{/if}
            </span>
            {#if columns.includes('frequency')}<span class="mw-freq">{row.frequencyText}</span>{/if}
            <!-- Mode/tone/shift share one tag row: on the desktop the wrapper
                 is transparent to the grid, on the phone it is a flex row, so
                 the mode badge can never overlap the tone (MOR-6204). -->
            <span class="mw-tags">
              {#if columns.includes('mode')}<span class="mw-mode">{row.mode}</span>{/if}
              {#if columns.includes('tone')}<span class="mw-tone">{row.tone}</span>{/if}
              {#if columns.includes('shift')}<span class="mw-shift">{row.shift}</span>{/if}
            </span>
            {#if columns.includes('group')}<span class="mw-group">{groupLabel(row.group)}</span>{/if}
          </button>
          {#if onClear !== undefined}
            <!-- MOR-6205: the radio place's Clear sits OUTSIDE the tune face
                 for the same reason (never a button inside a button). -->
            <span class="mw-actions">
              <UiButton
                icon
                label={t('core.memory.window.clear')}
                title={clearDisabledReason ?? t('core.memory.window.clear')}
                testid="mw-clear-{row.key}"
                disabled={clearDisabled}
                onclick={() => onClear?.(row)}
              >
                {#snippet children()}<svg viewBox="0 0 24 24" aria-hidden="true" class="mw-action-icon"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6" /></svg>{/snippet}
              </UiButton>
            </span>
          {:else if hasActions}
            <!-- MOR-6204: the local catalogue's row actions sit OUTSIDE the
                 tune face — a button inside a button is not valid HTML, and
                 the face stays a single "tune" target. -->
            <span class="mw-actions">
              <UiButton
                icon
                label={t('core.memory.window.rename')}
                testid="mw-rename-{row.key}"
                onclick={() => onRename?.(row)}
              >
                {#snippet children()}<svg viewBox="0 0 24 24" aria-hidden="true" class="mw-action-icon"><path d="M4 20h4l11-11-4-4L4 16v4zM13.5 6.5l4 4" /></svg>{/snippet}
              </UiButton>
              <UiButton
                icon
                label={t('core.memory.window.delete')}
                testid="mw-delete-{row.key}"
                onclick={() => onDelete?.(row)}
              >
                {#snippet children()}<svg viewBox="0 0 24 24" aria-hidden="true" class="mw-action-icon"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6" /></svg>{/snippet}
              </UiButton>
            </span>
          {/if}
        </div>
      {/if}
    {/each}
  </div>
</div>

<style>
  .mw-table {
    display: flex;
    flex-direction: column;
    min-height: 0;
    flex: 1;
    /* MOR-6204: the trailing space the row actions take — header and rows
       share it, so the columns stay aligned. Mirrors the two icon buttons
       (UiButton.is-icon), their 4px gap and the 8px right padding. */
    --mw-actions-w: calc(2 * var(--ui-icon-button) + 12px);
  }

  /* UiButton.is-icon grows to 44px on touch; the shared space follows. */
  @media (hover: none), (pointer: coarse) {
    .mw-table {
      --mw-actions-w: 100px;
    }
  }

  .mw-head {
    position: sticky;
    top: 0;
    z-index: 1;
    display: grid;
    grid-template-columns: var(--mw-cols);
    background: var(--ui-surface-soft);
    border-bottom: 1px solid var(--ui-line);
  }

  /* With row actions the header carries the same extra trailing column. */
  .mw-head.has-actions {
    grid-template-columns: var(--mw-cols) var(--mw-actions-w);
  }

  .mw-col {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    height: 34px;
    padding: 0;
    border: 0;
    background: transparent;
    color: var(--ui-text-soft);
    font: inherit;
    font-size: 12px;
    font-weight: 550;
    text-align: left;
    cursor: pointer;
  }

  .mw-col:hover {
    color: var(--ui-text);
    background: var(--ui-hover);
  }

  .mw-col svg {
    width: 13px;
    height: 13px;
    fill: none;
    stroke: currentColor;
    stroke-width: 1.7;
    stroke-linecap: round;
    stroke-linejoin: round;
  }

  .mw-col-number {
    padding-left: 26px;
  }

  .mw-rows {
    overflow-y: auto;
    min-height: 0;
    overscroll-behavior: contain;
  }

  .mw-line {
    border-bottom: 1px solid var(--ui-line-thin);
  }

  /* MOR-6204: with row actions the line is a flex row — the tune face keeps
     all free width, the actions their own. */
  .mw-line.has-actions {
    display: flex;
    align-items: center;
  }

  .mw-line.has-actions .mw-face {
    width: auto;
    flex: 1;
    min-width: 0;
  }

  .mw-actions {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 4px;
    flex: none;
    /* The fixed shared width: exactly what the header reserves. */
    box-sizing: border-box;
    width: var(--mw-actions-w);
    padding-right: 8px;
  }

  .mw-action-icon {
    width: 16px;
    height: 16px;
    fill: none;
    stroke: currentColor;
    stroke-width: 1.7;
    stroke-linecap: round;
    stroke-linejoin: round;
  }

  .mw-line:hover {
    background: var(--ui-hover);
  }

  .mw-line.is-observed {
    background: var(--ui-selected);
    box-shadow: inset 3px 0 var(--ui-accent);
  }

  .mw-face {
    display: grid;
    grid-template-columns: var(--mw-cols);
    align-items: center;
    gap: 0;
    width: 100%;
    min-height: 40px;
    padding: 5px 0;
    border: 0;
    border-radius: 0;
    background: transparent;
    color: var(--ui-text);
    font: inherit;
    font-size: 14px;
    text-align: left;
    cursor: pointer;
  }

  .mw-face:hover,
  .mw-face:active {
    background: transparent;
  }

  .mw-face:is(:disabled, [aria-disabled='true']) {
    /* MOR-6204: an untunable row (a view-only book, a lost connection) is
       visibly unavailable — dimmed with the not-allowed cursor — never a
       control that silently does nothing. */
    cursor: not-allowed;
    opacity: 0.55;
  }

  .mw-num {
    display: flex;
    align-items: center;
    gap: 6px;
    padding-left: 9px;
    font-size: 13px;
    color: var(--ui-text-soft);
    font-variant-numeric: tabular-nums;
  }

  .is-observed .mw-num,
  .is-observed .mw-name,
  .is-observed .mw-freq {
    color: var(--ui-accent);
  }

  .mw-speaker {
    width: 15px;
    height: 16px;
    fill: none;
    stroke: currentColor;
    stroke-width: 1.7;
    stroke-linecap: round;
    stroke-linejoin: round;
  }

  .mw-name {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px;
    min-width: 0;
    padding-right: 8px;
    font-weight: 600;
    overflow-wrap: anywhere;
  }

  .is-unreadable .mw-name {
    color: var(--ui-text-soft);
    font-weight: 450;
  }

  .mw-rx {
    padding: 0 4px;
    border-radius: 4px;
    background: var(--ui-solid);
    color: var(--ui-on-solid);
    font-size: 12px;
    font-weight: 700;
    font-style: normal;
    line-height: 16px;
    letter-spacing: 0.3px;
  }

  .mw-freq {
    font-family: ui-monospace, Menlo, monospace;
    font-weight: 550;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }

  .mw-mode {
    font-size: 12px;
    font-weight: 600;
    color: var(--ui-text-soft);
    white-space: nowrap;
  }

  /* Transparent wrapper: the tags stay direct grid items on the desktop. */
  .mw-tags {
    display: contents;
  }

  .mw-tone,
  .mw-shift,
  .mw-group {
    font-size: 13px;
    color: var(--ui-text-soft);
    font-variant-numeric: tabular-nums;
  }

  @container (max-width: 710px) {
    .mw-head {
      display: none;
    }

    .mw-face {
      grid-template-columns: 2.75rem minmax(0, 1fr) auto;
      grid-template-rows: auto auto;
      gap: 3px 0;
      min-height: 55px;
      /* The frequency sits at the row's right edge: keep the touch pad
         between it and the window edge, mirroring .mw-num's left pad. */
      padding: 7px 12px 7px 0;
    }

    .mw-num {
      grid-row: 1 / 3;
      padding-left: 4px;
      gap: 2px;
      font-size: 13px;
    }

    .mw-speaker {
      width: 13px;
      height: 13px;
    }

    .mw-name {
      display: block;
      min-width: 0;
      padding-right: 2px;
      overflow: hidden;
      font-size: 16px;
      font-weight: 650;
      white-space: nowrap;
      text-overflow: ellipsis;
    }

    .mw-freq {
      grid-column: 3;
      justify-self: end;
      font-size: 13px;
      /* The phone uses the normal UI font, not the desktop's monospace. */
      font-family: inherit;
    }

    .mw-group {
      grid-column: 2;
      grid-row: 2;
      max-width: 72px;
      min-width: 0;
      overflow: hidden;
      font-size: 12px;
      white-space: nowrap;
      text-overflow: ellipsis;
    }

    /* One flex row for the tags: the mode badge gets its own width and can
       never sit on top of the tone, however narrow the window (MOR-6204). */
    .mw-tags {
      grid-column: 3;
      grid-row: 2;
      display: flex;
      align-items: baseline;
      justify-content: flex-end;
      gap: 10px;
      min-width: 0;
    }

    .mw-mode,
    .mw-tone,
    .mw-shift {
      font-size: 12px;
      white-space: nowrap;
    }
  }
</style>

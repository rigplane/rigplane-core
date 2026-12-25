<!--
  "Edit channel" (MOR-6206): one stored radio channel, only the fields this
  radio's record carries. The dialog keeps the draft until the radio has the
  new record: a refusal is said here, next to what was typed.
-->
<script lang="ts">
  import { untrack } from 'svelte';
  import { t } from '$lib/i18n';
  import UiButton from '../components-v2/ui/UiButton.svelte';
  import UiCheckbox from '../components-v2/ui/UiCheckbox.svelte';
  import UiDialog from '../components-v2/ui/UiDialog.svelte';
  import UiSelect, { type UiSelectOption } from '../components-v2/ui/UiSelect.svelte';
  import UiTextField from '../components-v2/ui/UiTextField.svelte';
  import type { MemoryChangeDto, SendMemoryChange } from '../lib/types/memory-change';
  import type { MemoryEntryDto, MemoryField } from '../lib/types/memory-list';
  import { changeMessage } from './memory-change-text';
  import { draftFromEntry, editFromDraft, type DraftField } from './memory-edit-model';

  interface Props {
    /** The stored channel as last read. */
    entry: MemoryEntryDto;
    /** Its revision; the write goes ahead only if the radio still holds it. */
    revision: string;
    /** What this radio can change in a stored record. */
    editable: readonly MemoryField[];
    modes: readonly string[];
    /** The radio's own CTCSS tones in centi-Hz; empty: typed by hand. */
    tones?: readonly number[];
    /** "Group 1 · 07". */
    slotText: string;
    /** The confirm button; "Write to radio" unless the channel lives elsewhere. */
    saveLabel?: string;
    /** Why nothing can be written now (no connection, transmitting). */
    disabledReason?: string;
    send: SendMemoryChange;
    onDone: (answer: MemoryChangeDto) => void;
    onClose: () => void;
  }

  let {
    entry, revision, editable, modes, tones = [], slotText, saveLabel, disabledReason, send, onDone, onClose,
  }: Props = $props();

  let draft = $state(untrack(() => draftFromEntry(entry)));
  let badField = $state<DraftField | null>(null);
  let message = $state<string | null>(null);
  let busy = $state(false);
  /** After an unknown outcome a second press could write over the unknown. */
  let settled = $state(false);

  const OFFSET_PRESETS = ['600', '5000'];
  const can = $derived((field: MemoryField): boolean => editable.includes(field));
  const option = (value: string, label = value): UiSelectOption => ({ value, label });
  /** The stored value stays selectable even when the list does not name it. */
  function withStored(options: UiSelectOption[], stored: string): UiSelectOption[] {
    return stored === '' || options.some(({ value }) => value === stored) ? options : [option(stored), ...options];
  }

  const initial = untrack(() => draftFromEntry(entry));
  let modeOptions = $derived(withStored(modes.map((mode) => option(mode)), initial.mode));
  let filterOptions = $derived(withStored(['1', '2', '3'].map((value) => option(value, `FIL${value}`)), initial.filter));
  let shiftOptions = $derived(withStored([
    option('simplex', t('core.memory.edit.shiftOff')), option('minus', '−'), option('plus', '+'),
  ], initial.duplex));
  let toneOptions = $derived(withStored([
    option('off', t('core.memory.edit.toneOff')),
    ...(can('tone') ? [option('tone', t('core.memory.edit.toneTx'))] : []),
    ...(can('tsql') ? [option('tsql', t('core.memory.edit.toneSquelch'))] : []),
    ...(can('dtcs') ? [option('dtcs', t('core.memory.edit.toneDcs'))] : []),
  ], initial.toneMode));
  let toneValues = $derived(withStored(tones.map((tone) => option((tone / 100).toFixed(1))), draft.toneHz));

  function handleToneMode(mode: string): void {
    draft.toneMode = mode;
    // The record keeps a separate value for each tone mode: show its own.
    const stored = mode === 'tsql' ? entry.tsqlCentiHz : mode === 'tone' ? entry.toneCentiHz : null;
    if (stored != null) draft.toneHz = (stored / 100).toFixed(1);
  }

  async function save(): Promise<void> {
    if (busy || settled || disabledReason !== undefined) return;
    const result = editFromDraft(entry, draft);
    badField = result.ok ? null : result.field;
    message = null;
    if (!result.ok) return;
    if (Object.keys(result.edit).length === 0) {
      onClose();
      return;
    }
    busy = true;
    const answer = await send({
      group: entry.group, channel: entry.channel, expected: revision, action: 'edit', edit: result.edit,
    });
    busy = false;
    if (answer.outcome === 'done') {
      onDone(answer);
      return;
    }
    settled = answer.outcome === 'uncertain' || answer.outcome === 'changed';
    message = changeMessage(answer);
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key !== 'Enter' || event.isComposing || event.repeat) return;
    if (!(event.target instanceof HTMLInputElement) || event.target.type === 'checkbox') return;
    event.preventDefault();
    void save();
  }
</script>

<div class="me-host">
<UiDialog open title={t('core.memory.edit.title')} {onClose}>
  {#snippet meta()}{slotText}{/snippet}
  {#snippet children()}
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div class="me-form" data-testid="memory-edit" onkeydown={handleKeydown}>
      {#if can('name')}
        <UiTextField bind:value={draft.name} label={t('core.memory.window.column.name')} />
      {/if}
      <div class="me-pair">
        {#if can('frequency')}
          <UiTextField
            bind:value={draft.frequency}
            label={t('core.memory.window.column.frequency')}
            inputmode="decimal"
            title={entry.split ? t('core.memory.edit.splitNote') : undefined}
            invalid={badField === 'frequency'}
            error={badField === 'frequency' ? t('core.memory.edit.badFrequency') : ''}
          />
        {/if}
        {#if can('mode')}
          <UiSelect
            bind:value={draft.mode} options={modeOptions} testid="me-mode"
            label={t('core.memory.window.column.mode')}
          />
        {/if}
      </div>
      {#if can('duplex')}
        <div class="me-preset-row">
          <UiSelect
            bind:value={draft.duplex} options={shiftOptions} testid="me-shift"
            label={t('core.memory.edit.shift')}
          />
          {#if can('offset') && draft.duplex !== 'simplex'}
            <UiTextField
              bind:value={draft.offsetKhz}
              label={t('core.memory.edit.offset')}
              inputmode="decimal"
              invalid={badField === 'offsetKhz'}
              error={badField === 'offsetKhz' ? t('core.memory.edit.badOffset') : ''}
            />
            <div class="me-presets">
              {#each OFFSET_PRESETS as preset (preset)}
                <UiButton
                  testid="me-offset-{preset}"
                  chosen={draft.offsetKhz === preset}
                  onclick={() => { draft.offsetKhz = preset; }}
                >{#snippet children()}{preset}{/snippet}</UiButton>
              {/each}
            </div>
          {/if}
        </div>
      {/if}
      {#if can('toneMode')}
        <div class="me-pair">
          <UiSelect
            value={draft.toneMode} options={toneOptions} testid="me-tone"
            label={t('core.memory.edit.tone')} onchange={handleToneMode}
          />
          {#if draft.toneMode === 'tone' || draft.toneMode === 'tsql'}
            {#if tones.length > 0}
              <UiSelect
                bind:value={draft.toneHz} options={toneValues} testid="me-tone-value"
                label={t('core.memory.edit.toneValue')}
              />
            {:else}
              <UiTextField
                bind:value={draft.toneHz}
                label={t('core.memory.edit.toneValue')}
                inputmode="decimal"
                invalid={badField === 'toneHz'}
                error={badField === 'toneHz' ? t('core.memory.edit.badTone') : ''}
              />
            {/if}
          {:else if draft.toneMode === 'dtcs'}
            <UiTextField
              bind:value={draft.dtcs}
              label={t('core.memory.edit.code')}
              inputmode="numeric"
              invalid={badField === 'dtcs'}
              error={badField === 'dtcs' ? t('core.memory.edit.badCode') : ''}
            />
          {/if}
        </div>
      {/if}
      {#if can('filter') || can('dataMode')}
        <details class="me-more">
          <summary class="ui-focus-ring">{t('core.memory.edit.more')}</summary>
          <div class="me-pair">
            {#if can('filter')}
              <UiSelect
                bind:value={draft.filter} options={filterOptions} testid="me-filter"
                label={t('core.memory.edit.filter')}
              />
            {/if}
            {#if can('dataMode')}
              <UiCheckbox
                checked={draft.dataMode}
                label={t('core.memory.edit.data')}
                onchange={(checked) => { draft.dataMode = checked; }}
              />
            {/if}
          </div>
        </details>
      {/if}
      {#if message !== null}
        <p class="me-message" role="alert" data-testid="me-message">{message}</p>
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    <UiButton testid="me-cancel" onclick={onClose}>
      {#snippet children()}{t(settled ? 'common.action.close' : 'common.action.cancel')}{/snippet}
    </UiButton>
    <UiButton
      variant="primary"
      testid="me-save"
      {busy}
      disabled={settled || disabledReason !== undefined}
      title={disabledReason}
      onclick={() => void save()}
    >{#snippet children()}{saveLabel ?? t('core.memory.edit.save')}{/snippet}</UiButton>
  {/snippet}
</UiDialog>
</div>

<style>
  .me-host {
    display: contents;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
  }

  .me-form {
    display: grid;
    gap: var(--ui-gap-section);
  }

  .me-pair {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: var(--ui-gap);
    align-items: end;
  }

  .me-preset-row {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr)) auto;
    gap: var(--ui-gap);
    align-items: end;
  }

  .me-presets {
    display: flex;
    gap: var(--ui-gap);
  }

  .me-more summary {
    cursor: pointer;
    font-weight: 600;
  }

  .me-more[open] summary {
    margin-bottom: var(--ui-gap);
  }

  .me-message {
    margin: 0;
    font-size: 14px;
  }

  @media (max-width: 480px) {
    .me-preset-row {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }

    .me-presets {
      grid-column: 1 / -1;
    }
  }
</style>

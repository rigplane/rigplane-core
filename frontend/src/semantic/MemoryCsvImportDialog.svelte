<!--
  MOR-3649: CSV import into the "In RigPlane" list, with a preview. The file is
  untrusted: its text is only ever rendered as text, one bad row stops the
  whole import, and nothing in the list is replaced. The radio is not touched.
-->
<script lang="ts">
  import { t } from '$lib/i18n';
  import {
    importMemoryCsv,
    MAX_MEMORY_CSV_BYTES,
    MAX_MEMORY_CSV_ROWS,
    sampleMemoryCsv,
    suggestMemoryCsvMapping,
    type MemoryCsvFileErrorCode,
    type MemoryCsvImportResult,
    type MemoryCsvRowError,
  } from '../lib/memory-csv';
  import UiButton from '../components-v2/ui/UiButton.svelte';
  import UiCheckbox from '../components-v2/ui/UiCheckbox.svelte';
  import UiDialog from '../components-v2/ui/UiDialog.svelte';
  import UiSelect from '../components-v2/ui/UiSelect.svelte';
  import { loadMemoryChannels, MAX_MEMORY_CHANNELS, type MemoryEntry } from './memory-channels';
  import {
    applyCsvImport,
    assignNumbers,
    defaultChoice,
    mappingOf,
    MATCH_TARGETS,
    planCsvImport,
    recallMatch,
    rememberMatch,
    type ColumnMatch,
    type CsvImportPlan,
    type MatchTarget,
  } from './memory-csv-import';
  import { formatFrequencyText } from './memory-window-model';

  interface Props {
    /** The list as saved, after an import. */
    onImported: (channels: Map<number, MemoryEntry>) => void;
    onClose: () => void;
  }

  let { onImported, onClose }: Props = $props();

  const MODES = ['FM', 'AM', 'USB', 'LSB', 'CW'];

  let fileInput: HTMLInputElement | undefined = $state();
  let fileName = $state('');
  let text = '';
  let reading = 0;
  let problem = $state<string | null>(null);
  let sample = $state.raw<string[][]>([]);
  let match = $state<ColumnMatch | null>(null);
  let plan = $state.raw<CsvImportPlan | null>(null);
  let existing = $state.raw<Map<number, MemoryEntry>>(loadMemoryChannels());
  let chosen = $state.raw<ReadonlySet<number>>(new Set<number>());
  let fallbackMode = $state('');
  let imported = $state<number | null>(null);

  let numbers = $derived(plan === null ? new Map<number, number>() : assignNumbers(plan, chosen, existing));
  let free = $derived(MAX_MEMORY_CHANNELS - existing.size);
  let modeNeeded = $derived(plan?.rows.some((row) => row.mode === null && chosen.has(row.line)) ?? false);
  let canImport = $derived(
    plan !== null && plan.errorCount === 0 && chosen.size > 0
      && numbers.size === chosen.size && (!modeNeeded || fallbackMode !== ''),
  );
  let matchProblem = $derived.by(() => {
    if (match === null) return null;
    const used = match.targets.filter((target) => target !== 'not-used');
    if (!used.includes('frequencyHz')) return t('core.memory.csv.matchFrequency');
    return new Set(used).size !== used.length ? t('core.memory.csv.matchTwice') : null;
  });

  const camel = (code: string): string => code.replace(/-([a-z])/g, (_, letter: string) => letter.toUpperCase());

  function fileProblem(code: MemoryCsvFileErrorCode | 'bad-encoding' | 'unreadable' | 'no-rows', value: string | null): string {
    return t(`core.memory.csv.file.${camel(code)}`, { value: value ?? '', limit: MAX_MEMORY_CSV_ROWS });
  }

  function rowProblem(line: number, error: MemoryCsvRowError | null): string {
    const what = t(`core.memory.csv.problem.${camel(error?.code ?? 'bad-format')}`, {
      value: (error?.value ?? '').slice(0, 40),
    });
    return error?.column
      ? t('core.memory.csv.errorAt', { line, column: error.column, problem: what })
      : t('core.memory.csv.errorLine', { line, problem: what });
  }

  function reset(): void {
    problem = null;
    sample = [];
    match = null;
    plan = null;
    imported = null;
    fallbackMode = '';
    text = '';
  }

  async function handleFile(event: Event): Promise<void> {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = ''; // the same file, corrected, can be chosen again
    if (!file) return;
    const turn = ++reading; // a second choice overtakes a slow first one
    reset();
    fileName = file.name;
    if (file.size > MAX_MEMORY_CSV_BYTES) {
      problem = fileProblem('file-too-large', null);
      return;
    }
    let bytes: ArrayBuffer;
    try {
      bytes = await file.arrayBuffer();
    } catch {
      if (turn !== reading) return;
      problem = fileProblem('unreadable', null);
      return;
    }
    if (turn !== reading) return;
    try {
      text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    } catch {
      problem = fileProblem('bad-encoding', null);
      return;
    }
    const result = importMemoryCsv(text);
    if (result.fileError?.code === 'unknown-layout') openMatch();
    else showResult(result);
  }

  /** An unknown layout: the user says what each column holds, once. */
  function openMatch(): void {
    sample = sampleMemoryCsv(text, 3);
    const header = (sample[0] ?? []).map((cell) => cell.trim());
    const seen = new Set<string>();
    const targets = suggestMemoryCsvMapping(header).map((target): MatchTarget => {
      const offered = MATCH_TARGETS.find((candidate) => candidate === target) ?? 'not-used';
      if (offered === 'not-used' || seen.has(offered)) return 'not-used';
      seen.add(offered);
      return offered;
    });
    match = recallMatch(header) ?? { targets, hasHeader: true };
  }

  function confirmMatch(): void {
    if (match === null || matchProblem !== null) return;
    const used = $state.snapshot(match);
    const result = importMemoryCsv(text, { mapping: mappingOf(used), hasHeader: used.hasHeader });
    if (result.fileError === null) {
      rememberMatch((sample[0] ?? []).map((cell) => cell.trim()), used);
    }
    match = null;
    showResult(result);
  }

  function showResult(result: MemoryCsvImportResult): void {
    if (result.fileError !== null) {
      problem = fileProblem(result.fileError.code, result.fileError.value);
      return;
    }
    if (result.rows.length === 0) {
      problem = fileProblem('no-rows', null);
      return;
    }
    existing = loadMemoryChannels();
    plan = planCsvImport(result, existing);
    chosen = defaultChoice(plan, existing);
  }

  function toggle(line: number, on: boolean): void {
    const next = new Set(chosen);
    if (on) next.add(line);
    else next.delete(line);
    chosen = next;
  }

  function confirmImport(): void {
    if (plan === null || !canImport) return;
    const outcome = applyCsvImport(plan, chosen, fallbackMode || null);
    if (outcome.status === 'saved') {
      plan = null;
      problem = null;
      imported = outcome.count;
      onImported(outcome.channels);
      return;
    }
    problem = t(outcome.status === 'no-room' ? 'core.memory.csv.importNoRoom' : 'core.memory.csv.importNotSaved');
    existing = loadMemoryChannels();
  }
</script>

<UiDialog open wide title={t('core.memory.csv.importTitle')} {onClose}>
  {#snippet meta()}{fileName}{/snippet}
  {#snippet children()}
    <div class="mc-body">
      <input
        bind:this={fileInput}
        type="file"
        hidden
        accept=".csv,.txt,text/csv,text/plain"
        data-testid="mc-file"
        onchange={(event) => void handleFile(event)}
      />
      {#if problem !== null}<p class="mc-error" role="alert" data-testid="mc-problem">{problem}</p>{/if}
      {#if imported !== null}
        <p role="status" data-testid="mc-imported">{t('core.memory.csv.imported', { count: imported })}</p>
      {:else if match !== null}
        <p>{t('core.memory.csv.matchAsk')}</p>
        <UiCheckbox bind:checked={match.hasHeader} label={t('core.memory.csv.hasHeader')} />
        <div class="mc-scroll mc-match">
          {#each match.targets as _, index (index)}
            <div class="mc-match-row">
              <span class="mc-match-name">
                <strong>{(match.hasHeader && sample[0]?.[index]?.trim()) || t('core.memory.csv.column', { number: index + 1 })}</strong>
                <small>{sample.slice(match.hasHeader ? 1 : 0).map((row) => row[index]?.trim()).filter(Boolean).join(' · ')}</small>
              </span>
              <UiSelect
                testid="mc-match-{index}"
                ariaLabel={sample[0]?.[index]?.trim() || t('core.memory.csv.column', { number: index + 1 })}
                options={MATCH_TARGETS.map((target) => ({ value: target, label: t(`core.memory.csv.field.${camel(target)}`) }))}
                value={match.targets[index]}
                onchange={(value) => { if (match) match.targets[index] = value as MatchTarget; }}
              />
            </div>
          {/each}
        </div>
      {:else if plan !== null}
        {#if plan.errorCount > 0}
          <p class="mc-error" role="alert" data-testid="mc-errors">{t('core.memory.csv.errorsBlock', { count: plan.errorCount })}</p>
        {:else}
          <p data-testid="mc-chosen">{t('core.memory.csv.chosen', { count: chosen.size, free })}</p>
        {/if}
        {#if plan.lostColumns.length > 0}
          <p data-testid="mc-lost">{t('core.memory.csv.importLost', { columns: plan.lostColumns.join(', ') })}</p>
        {/if}
        {#if modeNeeded}
          <UiSelect
            testid="mc-mode"
            label={t('core.memory.csv.modeMissing')}
            options={[{ value: '', label: t('core.memory.csv.modeChoose') }, ...MODES.map((mode) => ({ value: mode, label: mode }))]}
            bind:value={fallbackMode}
          />
        {/if}
        <ul class="mc-scroll mc-rows" data-testid="mc-rows">
          {#each plan.rows as row (row.line)}
            <li data-testid="mc-row-{row.line}" class:is-error={row.kind === 'error'}>
              {#if row.kind === 'error'}
                <span class="mc-wide">{rowProblem(row.line, row.error)}</span>
              {:else}
                <span class="mc-number">{numbers.get(row.line) ?? ''}</span>
                <span class="mc-name">
                  {#if row.kind === 'new'}
                    <UiCheckbox
                      checked={chosen.has(row.line)}
                      label={row.name}
                      onchange={(on) => toggle(row.line, on)}
                    />
                  {:else}{row.name}{/if}
                </span>
                <span>{row.frequencyHz === null ? '' : formatFrequencyText(row.frequencyHz)} {row.mode ?? fallbackMode}</span>
                <small>{row.kind === 'new' ? t('core.memory.csv.status.new') : t('core.memory.csv.status.already')}</small>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
      {#if match === null && imported === null}
        <div>
          <UiButton testid="mc-choose" onclick={() => fileInput?.click()}>
            {#snippet children()}{fileName === '' ? t('core.memory.csv.chooseFile') : t('core.memory.csv.chooseAnother')}{/snippet}
          </UiButton>
        </div>
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    <UiButton testid="mc-import-close" onclick={onClose}>
      {#snippet children()}{imported !== null ? t('common.action.close') : t('common.action.cancel')}{/snippet}
    </UiButton>
    {#if match !== null}
      <UiButton
        variant="primary"
        testid="mc-match-next"
        disabled={matchProblem !== null}
        title={matchProblem ?? undefined}
        onclick={confirmMatch}
      >{#snippet children()}{t('core.memory.csv.next')}{/snippet}</UiButton>
    {:else if plan !== null}
      <UiButton variant="primary" testid="mc-import-go" disabled={!canImport} onclick={confirmImport}>
        {#snippet children()}{t('core.memory.csv.importGo')}{/snippet}
      </UiButton>
    {/if}
  {/snippet}
</UiDialog>

<style>
  .mc-body {
    display: grid;
    gap: var(--ui-gap);
    min-width: 0;
  }

  .mc-body p {
    margin: 0;
  }

  .mc-error,
  .mc-rows .is-error {
    color: var(--ui-danger);
  }

  .mc-scroll {
    max-height: 46vh;
    overflow: auto;
  }

  .mc-match {
    display: grid;
    gap: var(--ui-gap);
  }

  .mc-match-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    align-items: center;
    gap: var(--ui-gap);
  }

  .mc-match-name {
    display: grid;
    min-width: 0;
  }

  .mc-match-name small,
  .mc-rows small {
    color: var(--ui-text-soft);
    font-size: 12px;
  }

  .mc-match-name small {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .mc-rows {
    margin: 0;
    padding: 0;
    list-style: none;
    border: 1px solid var(--ui-line);
    border-radius: var(--ui-radius);
  }

  .mc-rows li {
    display: grid;
    grid-template-columns: 28px minmax(0, 1fr) auto 96px;
    align-items: center;
    gap: var(--ui-gap);
    padding: 7px 10px;
    border-bottom: 1px solid var(--ui-line-thin);
    font-size: 13px;
  }

  .mc-rows li:last-child {
    border-bottom: 0;
  }

  .mc-wide {
    grid-column: 1 / -1;
  }

  .mc-number {
    color: var(--ui-text-soft);
    text-align: right;
  }

  @media (max-width: 600px) {
    .mc-rows li {
      grid-template-columns: 24px minmax(0, 1fr) auto;
    }

    .mc-rows small {
      grid-column: 2 / -1;
    }
  }
</style>

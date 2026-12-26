<!--
  MOR-3649: CSV import into the "In RigPlane" list, with a preview. The file is
  untrusted: its text is only ever rendered as text, and one bad row stops the
  whole import. A row whose number is in use is left out unless the user ticks
  it. The radio is not touched.
-->
<script lang="ts">
  import { t } from '$lib/i18n';
  import {
    formatCsvMode,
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
    csvModeQuestions,
    defaultChoice,
    mappingOf,
    occupiedNumbers,
    MATCH_TARGETS,
    planCsvImport,
    recallMatch,
    rememberMatch,
    type ColumnMatch,
    type CsvImportPlan,
    type CsvImportRow,
    type CsvModeQuestion,
    type MatchTarget,
  } from './memory-csv-import';
  import { formatFrequencyText } from './memory-window-model';

  interface Props {
    /** The connected radio's modes; empty without a radio. */
    modes: readonly string[];
    /** The list as saved, after an import. */
    onImported: (channels: Map<number, MemoryEntry>) => void;
    onClose: () => void;
  }

  let { modes, onImported, onClose }: Props = $props();

  const STATUS = {
    new: 'core.memory.csv.status.new',
    'number-in-use': 'core.memory.csv.status.inUse',
    'already-there': 'core.memory.csv.status.already',
  } as const;
  /** Offered for a row without a mode when no radio is connected. */
  const COMMON_MODES = ['FM', 'AM', 'USB', 'LSB', 'CW'];

  let fileInput: HTMLInputElement | undefined = $state();
  let fileName = $state('');
  let text = '';
  let reading = 0;
  let problem = $state<string | null>(null);
  let sample = $state.raw<string[][]>([]);
  let match = $state<ColumnMatch | null>(null);
  let plan = $state.raw<CsvImportPlan | null>(null);
  let result: MemoryCsvImportResult | null = null;
  /** The file's own name of the column read as the channel number. */
  let numberColumn = $state<string | null>(null);
  let occupied = $state.raw<ReadonlySet<number>>(new Set<number>());
  let chosen = $state.raw<ReadonlySet<number>>(new Set<number>());
  /** The user's answers, by the file's mode ('' for rows without one). */
  let modeAnswers = $state<Record<string, string>>({});
  let imported = $state<{ count: number; skipped: number } | null>(null);

  let numbers = $derived(plan === null ? new Map<number, number>() : assignNumbers(plan, chosen, occupied));
  let free = $derived(MAX_MEMORY_CHANNELS - occupied.size);
  let modeOptions = $derived(modes.length > 0 ? modes : COMMON_MODES);
  let modeQuestions = $derived(plan === null ? [] : csvModeQuestions(plan, modes));
  let modesAnswered = $derived(
    plan?.rows.every((row) => !chosen.has(row.line) || modeOf(row) !== null) ?? false,
  );
  let canImport = $derived(
    plan !== null && plan.errorCount === 0 && chosen.size > 0
      && numbers.size === chosen.size && modesAnswered,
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

  function answerOf(question: CsvModeQuestion): string | null {
    const picked = modeAnswers[question.fileMode ?? ''];
    if (picked === '') return null; // "Choose…" picked again
    // The radio can change under the open window: an answer it lacks is none.
    return picked !== undefined && modeOptions.includes(picked) ? picked : question.suggested;
  }

  /** The mode the row is imported with; null until the user picks one. */
  function modeOf(row: CsvImportRow): string | null {
    const question = modeQuestions.find((candidate) => candidate.fileMode === row.mode);
    return question === undefined ? row.mode : answerOf(question);
  }

  function modeText(row: CsvImportRow): string {
    const mode = modeOf(row);
    if (row.kind === 'already-there' || row.mode === null || mode === row.mode) return mode ?? row.mode ?? '';
    return `${formatCsvMode(row.mode).text} → ${mode ?? '?'}`;
  }

  function reset(): void {
    problem = null;
    sample = [];
    match = null;
    plan = null;
    imported = null;
    modeAnswers = {};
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
    const read = importMemoryCsv(text);
    if (read.fileError?.code === 'unknown-layout') openMatch();
    else showResult(read);
  }

  /** No row has a usable channel number, so that column holds something else. */
  let numbersUnusable = $derived(
    plan !== null && plan.rows.every((row) => row.error !== null && row.error.column === numberColumn),
  );

  /** An unknown layout: the user says what each column holds, once. */
  function openMatch(withoutNumbers = false): void {
    sample = sampleMemoryCsv(text, 3);
    const header = (sample[0] ?? []).map((cell) => cell.trim());
    const seen = new Set<string>();
    const targets = suggestMemoryCsvMapping(header).map((target): MatchTarget => {
      const offered = MATCH_TARGETS.find((candidate) => candidate === target) ?? 'not-used';
      if (offered === 'not-used' || seen.has(offered)) return 'not-used';
      if (withoutNumbers && offered === 'channel') return 'not-used';
      seen.add(offered);
      return offered;
    });
    match = recallMatch(header) ?? { targets, hasHeader: true };
    plan = null;
  }

  function confirmMatch(): void {
    if (match === null || matchProblem !== null) return;
    const used = $state.snapshot(match);
    const read = importMemoryCsv(text, { mapping: mappingOf(used), hasHeader: used.hasHeader });
    if (read.fileError === null) {
      rememberMatch((sample[0] ?? []).map((cell) => cell.trim()), used);
    }
    match = null;
    showResult(read);
  }

  function showResult(read: MemoryCsvImportResult): void {
    if (read.fileError !== null) {
      problem = fileProblem(read.fileError.code, read.fileError.value);
      return;
    }
    if (read.rows.length === 0) {
      problem = fileProblem('no-rows', null);
      return;
    }
    result = read;
    numberColumn = read.dialect.fieldColumns.channel ?? null;
    preview(read);
  }

  /** Compare the file with the list as it is now. */
  function preview(read: MemoryCsvImportResult): void {
    occupied = occupiedNumbers();
    plan = planCsvImport(read, loadMemoryChannels(), occupied, modes);
    chosen = defaultChoice(plan, occupied);
  }

  function toggle(line: number, on: boolean): void {
    const next = new Set(chosen);
    if (on) next.add(line);
    else next.delete(line);
    chosen = next;
  }

  function confirmImport(): void {
    if (plan === null || !canImport) return;
    const outcome = applyCsvImport(plan, numbers, modeOf);
    if (outcome.status === 'saved') {
      plan = null;
      problem = null;
      imported = { count: outcome.count, skipped: outcome.skipped };
      onImported(outcome.channels);
      return;
    }
    if (outcome.status === 'list-changed') {
      problem = t('core.memory.csv.importListChanged');
      if (result !== null) preview(result);
    } else {
      problem = t('core.memory.csv.importNotSaved');
    }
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
        <div class="mc-result" role="status" data-testid="mc-imported">
          <p>{t('core.memory.csv.importedWhere')}</p>
          <p>{t('core.memory.csv.imported', { count: imported.count })}</p>
          {#if imported.skipped > 0}
            <p data-testid="mc-skipped">{t('core.memory.csv.importedSkipped', { count: imported.skipped })}</p>
          {/if}
        </div>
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
        {#if plan.inUseCount > 0}
          <p data-testid="mc-in-use">{t('core.memory.csv.numberInUse', { count: plan.inUseCount })}</p>
        {/if}
        {#if plan.lostColumns.length > 0}
          <p data-testid="mc-lost">{t('core.memory.csv.importLost', { columns: plan.lostColumns.join(', ') })}</p>
        {/if}
        {#each modeQuestions as question (question.fileMode)}
          <UiSelect
            testid={question.fileMode === null ? 'mc-mode' : `mc-mode-${question.label}`}
            label={question.fileMode === null
              ? t('core.memory.csv.modeMissing')
              : t('core.memory.csv.modeUnsupported', { mode: question.label, count: question.count })}
            options={[{ value: '', label: t('core.memory.csv.modeChoose') }, ...modeOptions.map((mode) => ({ value: mode, label: mode }))]}
            value={answerOf(question) ?? ''}
            onchange={(value) => { modeAnswers[question.fileMode ?? ''] = value; }}
          />
        {/each}
        <ul class="mc-scroll mc-rows" data-testid="mc-rows">
          {#each plan.rows as row (row.line)}
            <li data-testid="mc-row-{row.line}" class:is-error={row.kind === 'error'}>
              {#if row.kind === 'error'}
                <span class="mc-wide">{rowProblem(row.line, row.error)}</span>
              {:else}
                <span class="mc-number">{numbers.get(row.line) ?? ''}</span>
                <span class="mc-name">
                  {#if row.kind !== 'already-there'}
                    <UiCheckbox
                      checked={chosen.has(row.line)}
                      label={row.name}
                      onchange={(on) => toggle(row.line, on)}
                    />
                  {:else}{row.name}{/if}
                </span>
                <span>{row.frequencyHz === null ? '' : formatFrequencyText(row.frequencyHz)} {modeText(row)}</span>
                <small>{t(STATUS[row.kind])}</small>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
      {#if match === null && imported === null}
        <div class="mc-actions">
          {#if numbersUnusable}
            <UiButton
              testid="mc-match-open"
              title={t('core.memory.csv.matchOpenTooltip')}
              onclick={() => openMatch(true)}
            >{#snippet children()}{t('core.memory.csv.matchOpen')}{/snippet}</UiButton>
          {/if}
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

  .mc-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--ui-gap);
  }

  .mc-result {
    display: grid;
    gap: 6px;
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
    grid-template-columns: 28px minmax(0, 1fr) auto 116px;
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

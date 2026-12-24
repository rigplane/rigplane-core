<!--
  Move, copy or clear several channels (MOR-6207). The table is the plan: it
  shows every old and new number before anything is written, and the same rows
  then report how each one ended.
-->
<script lang="ts">
  import { onDestroy } from 'svelte';
  import { t } from '$lib/i18n';
  import UiButton from '../components-v2/ui/UiButton.svelte';
  import UiDialog from '../components-v2/ui/UiDialog.svelte';
  import UiSelect, { type UiSelectOption } from '../components-v2/ui/UiSelect.svelte';
  import type { MemoryChangeDto, SendMemoryChange } from '../lib/types/memory-change';
  import { planClear, planTransfer, type KnownSlot, type PlanSource } from './memory-address-plan';
  import { changeMessage } from './memory-change-text';
  import {
    runTransfer, summarize, waitingReports, type StepReport, type TransferKind,
  } from './memory-transfer-run';

  interface Props {
    kind: TransferKind;
    /** The marked channels, in the order they are to be placed. */
    sources: readonly PlanSource[];
    /** Every slot the book has read, free ones included. */
    slots: readonly KnownSlot[];
    channels: { first: number; last: number };
    /** One entry per group; a single one shows no group picker. */
    groupOptions: UiSelectOption[];
    /** The group offered first. */
    group: number;
    slotLabel: (group: number, channel: number) => string;
    disabledReason?: string;
    send: SendMemoryChange;
    /** A slot was read back: update its row. */
    onChanged: (answer: MemoryChangeDto) => void;
    onClose: () => void;
  }

  let {
    kind, sources, slots, channels, groupOptions, group, slotLabel, disabledReason, send, onChanged, onClose,
  }: Props = $props();

  let chosenGroup = $state<number | null>(null);
  let from = $state<number | null>(null);
  let reports = $state.raw<StepReport[] | null>(null);
  let running = $state(false);
  let closed = false;
  onDestroy(() => { closed = true; });

  let targetGroup = $derived(chosenGroup ?? group);
  let fromChannel = $derived(from ?? channels.first);
  let plan = $derived(
    kind === 'clear'
      ? { ok: true as const, steps: planClear(sources) }
      : planTransfer(sources, slots, targetGroup, fromChannel),
  );
  let table = $derived(reports ?? (plan.ok ? waitingReports(plan.steps) : []));
  let summary = $derived(reports === null || running ? null : summarize(reports));
  /** What stopped the run, in words; the rows say where. */
  let problem = $derived.by(() => {
    const bad = reports?.find((report) => report.answer !== null);
    if (!bad?.answer) return null;
    return bad.state === 'copied' ? t('core.memory.transfer.copiedNote') : changeMessage(bad.answer);
  });

  const GO = {
    move: 'core.memory.transfer.goMove', copy: 'core.memory.transfer.goCopy', clear: 'core.memory.transfer.goClear',
  } as const;
  let numberOptions = $derived<UiSelectOption[]>(
    Array.from({ length: channels.last - channels.first + 1 }, (_, i) => {
      const channel = channels.first + i;
      return { value: String(channel), label: String(channel).padStart(2, '0') };
    }),
  );

  async function run(): Promise<void> {
    if (running || reports !== null || !plan.ok || disabledReason !== undefined) return;
    // The confirmed plan is what runs, whatever the book learns meanwhile.
    const steps = plan.steps;
    running = true;
    reports = waitingReports(steps);
    reports = await runTransfer(kind, steps, send, {
      onReport: (next) => { reports = next; },
      onChanged,
      stopped: () => closed || disabledReason !== undefined,
    });
    running = false;
  }
</script>

<div class="mt-host">
<UiDialog open wide title={t(`core.memory.transfer.${kind}`, { count: sources.length })} {onClose}>
  {#snippet children()}
    <div class="mt-body" data-testid="memory-transfer">
      {#if kind !== 'clear' && reports === null}
        <div class="mt-pick">
          {#if groupOptions.length > 1}
            <UiSelect
              label={t('core.memory.window.column.group')}
              options={groupOptions}
              value={String(targetGroup)}
              testid="mt-group"
              onchange={(value) => { chosenGroup = Number(value); }}
            />
          {/if}
          <UiSelect
            label={t('core.memory.transfer.fromNumber')}
            options={numberOptions}
            value={String(fromChannel)}
            testid="mt-from"
            onchange={(value) => { from = Number(value); }}
          />
        </div>
      {/if}
      {#if !plan.ok && reports === null}
        <p class="mt-message" role="alert" data-testid="mt-no-room">
          {t('core.memory.transfer.noRoom', { needed: plan.needed, free: plan.free })}
        </p>
      {:else}
        <table>
          <thead>
            <tr>
              <th scope="col">{kind === 'clear' ? t('core.memory.window.column.number') : t('core.memory.transfer.from')}</th>
              {#if kind !== 'clear'}<th scope="col">{t('core.memory.transfer.to')}</th>{/if}
              {#if reports !== null}<th scope="col"></th>{/if}
            </tr>
          </thead>
          <tbody>
            {#each table as { step, state } (step.source.row.key)}
              <tr data-testid="mt-row" data-state={state}>
                <td>
                  <strong>{step.source.row.name || step.source.row.frequencyText}</strong>
                  <small>{slotLabel(step.source.group, step.source.channel)}</small>
                  <small>{step.source.row.frequencyText} {step.source.row.mode}</small>
                </td>
                {#if step.target !== null}
                  <td><strong>{slotLabel(step.target.group, step.target.channel)}</strong></td>
                {/if}
                {#if reports !== null}<td class="mt-state">{t(`core.memory.transfer.state.${state}`)}</td>{/if}
              </tr>
            {/each}
          </tbody>
        </table>
      {/if}
      {#if problem !== null}
        <p class="mt-message" role="alert" data-testid="mt-problem">{problem}</p>
      {/if}
      {#if summary !== null && problem !== null}
        <p class="mt-message" role="status" data-testid="mt-summary">
          {t('core.memory.transfer.summary', {
            done: summary.done, uncertain: summary.uncertain, untouched: summary.untouched,
          })}
        </p>
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    {#if reports !== null && !running}
      <UiButton variant="primary" testid="mt-close" onclick={onClose}>
        {#snippet children()}{t('common.action.close')}{/snippet}
      </UiButton>
    {:else}
      <UiButton testid="mt-cancel" onclick={onClose}>
        {#snippet children()}{t('common.action.cancel')}{/snippet}
      </UiButton>
      <UiButton
        variant={kind === 'clear' ? 'danger' : 'primary'}
        testid="mt-go"
        busy={running}
        disabled={!plan.ok || disabledReason !== undefined}
        title={disabledReason}
        onclick={() => void run()}
      >{#snippet children()}{t(GO[kind])}{/snippet}</UiButton>
    {/if}
  {/snippet}
</UiDialog>
</div>

<style>
  .mt-host {
    display: contents;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
  }

  .mt-body {
    display: grid;
    gap: var(--ui-gap-section);
  }

  .mt-pick {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
    gap: var(--ui-gap);
  }

  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 14px;
  }

  th,
  td {
    padding: 8px 0;
    border-bottom: 1px solid var(--ui-line-thin);
    text-align: left;
  }

  th {
    color: var(--ui-text-soft);
    font-size: 13px;
  }

  td small {
    display: block;
    color: var(--ui-text-soft);
    font-size: 13px;
  }

  .mt-state {
    text-align: right;
  }

  .mt-message {
    margin: 0;
    font-size: 14px;
  }
</style>

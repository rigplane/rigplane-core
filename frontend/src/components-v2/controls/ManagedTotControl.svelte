<script lang="ts">
  import { CAPABILITY_ATTRIBUTE, TRANSMIT_CAPABILITIES } from '$lib/transmit-capabilities';
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { onDestroy } from 'svelte';
  import { runtime } from '$lib/runtime';
  import { getManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';

  const tx = getManagedAppTxController();
  const initial = tx.snapshot();
  let txState = $state.raw(initial);
  let draft = $state(initial.fresh && initial.configuredSeconds !== null
    ? String(initial.configuredSeconds)
    : '');
  let dirty = $state(false);
  let saving = $state(false);
  let error = $state<string | null>(null);

  const stopWatching = tx.subscribe((next) => {
    txState = next;
    if (!dirty && next.fresh) {
      draft = next.configuredSeconds === null ? '' : String(next.configuredSeconds);
    }
  });
  onDestroy(stopWatching);

  function updateDraft(value: string): void {
    draft = value;
    dirty = true;
    error = null;
  }

  async function save(): Promise<void> {
    if (runtime.remoteController) return;
    const trimmed = draft.trim();
    const configuredSeconds = trimmed === '' ? null : Number(trimmed);
    if (configuredSeconds !== null
      && (!Number.isFinite(configuredSeconds) || configuredSeconds <= 0)) {
      error = 'Enter a positive number, or leave blank to disable';
      return;
    }
    saving = true;
    error = null;
    try {
      await tx.setTot(configuredSeconds);
      dirty = false;
      const canonical = tx.snapshot();
      if (canonical.fresh) {
        draft = canonical.configuredSeconds === null ? '' : String(canonical.configuredSeconds);
      }
    } catch {
      error = 'TOT update failed';
    } finally {
      saving = false;
    }
  }
</script>

<div class="managed-tot-control" data-testid="managed-tot-control">
  <div class="managed-tot-readout">
    <span class="tot-readout" data-testid="managed-tot-current">
      <span class="tot-live">
        LIMIT {#if txState.fresh}{txState.configuredSeconds === null ? 'OFF' : `${txState.configuredSeconds}s`}{/if}
      </span>
    </span>
    {#if txState.remainingMs !== null}
      <span data-testid="managed-tot-countdown">REMAINING {Math.ceil(txState.remainingMs / 1000)}s</span>
    {/if}
  </div>
  {#if !runtime.remoteController}
  <div class="managed-tot-editor">
    <label for="managed-tot-draft">TOT seconds</label>
    <input
      id="managed-tot-draft"
      data-testid="managed-tot-draft"
      type="number"
      inputmode="decimal"
      min="0"
      step="any"
      placeholder="OFF"
      value={draft}
      disabled={!txState.fresh || saving}
      title={controlTooltip('totEdit')}
      oninput={(event) => updateDraft(event.currentTarget.value)}
    />
    <button
      type="button"
      data-testid="managed-tot-save" {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txTimeoutSave.id }}
      title={controlTooltip('totApply')}
      disabled={!txState.fresh || saving || !dirty}
      onclick={() => { void save(); }}
    >
      {saving ? 'SAVING…' : 'APPLY'}
    </button>
  </div>
  <div class="managed-tot-help">Blank disables the software limit.</div>
  {/if}
  {#if error}
    <div class="managed-tot-error" data-testid="managed-tot-error">{error}</div>
  {/if}
</div>

<style>
  .managed-tot-control {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding-top: 8px;
    border-top: 1px solid var(--v2-border);
    font-family: 'Roboto Mono', monospace;
  }

  .managed-tot-readout,
  .managed-tot-editor {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .managed-tot-readout {
    justify-content: space-between;
    color: var(--v2-text-primary, #e5e7eb);
    font-size: 10px;
    font-weight: 700;
  }

  /* MOR-2674 (owner rule, 2026-09-26): a stale TX snapshot is unread — the
     LIMIT label stays, the value goes blank (unlit LCD segment), never a
     dash run. The reservation is a minimum on the value element itself,
     derived from the formatter's widest of 'OFF' and an integer seconds
     value of up to four digits ('LIMIT 9999s' → 11ch in Roboto Mono), so
     the first reading cannot move anything. A wider legal value (an
     API-configured 5-digit seconds, or a fraction) grows the box instead
     of overlapping the REMAINING span. */
  .managed-tot-readout .tot-readout {
    font-variant-numeric: tabular-nums;
  }

  .managed-tot-readout .tot-live {
    display: inline-block;
    min-inline-size: 11ch;
    white-space: nowrap;
  }

  .managed-tot-editor label {
    flex: 1;
    color: var(--v2-text-subdued, #aaa);
    font-size: 10px;
  }

  .managed-tot-editor input {
    box-sizing: border-box;
    width: 70px;
    padding: 5px 6px;
    border: 1px solid var(--v2-border);
    border-radius: 3px;
    background: var(--v2-bg-darkest, #111);
    color: var(--v2-text-primary, #e5e7eb);
    font: inherit;
  }

  .managed-tot-editor button {
    padding: 5px 7px;
    border: 1px solid var(--v2-border);
    border-radius: 3px;
    background: transparent;
    color: var(--v2-accent-orange, #f59e0b);
    font: inherit;
    font-size: 9px;
    font-weight: 700;
  }

  .managed-tot-editor :disabled {
    cursor: not-allowed;
    opacity: 0.5;
  }

  .managed-tot-help,
  .managed-tot-error {
    font-size: 9px;
    line-height: 1.3;
  }

  .managed-tot-help {
    color: var(--v2-text-dim, #888);
  }

  .managed-tot-error {
    color: var(--v2-accent-red, #ef4444);
  }
</style>

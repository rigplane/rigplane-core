<script lang="ts">
  // MOR-4596: the TX microphone processing switch. One control, hosted in the
  // TX levels dialog (TxPanel: phone TX settings sheet and the standard
  // sidebars) and in the desktop Settings dialog where TxPanel is replaced by
  // the semantic deck. The mode is a per-browser preference read at the next
  // capture start.
  import { CAPABILITY_ATTRIBUTE, TRANSMIT_CAPABILITIES } from '$lib/transmit-capabilities';
  import { t } from '$lib/i18n';
  import {
    getTxMicProcessing,
    setTxMicProcessing,
    type TxMicProcessing,
  } from '$lib/stores/tx-mic-processing.svelte';

  const modes: readonly TxMicProcessing[] = ['raw', 'browser'];
  const mode = $derived(getTxMicProcessing());
  // Instance-unique radio-group name: the sheet and the nested TX levels
  // dialog can mount a copy each (phone TX settings), and one shared name
  // would let the native grouping uncheck the other copy's input.
  const groupId = $props.id();
  const groupName = `tx-mic-processing-${groupId}`;
  /**
   * MOR-6325 — the desktop Settings dialog shows this control inside its own
   * card: the card heading carries the label, so the fieldset legend would
   * repeat it. Bare keeps the two choices, the accessible name and the help,
   * and drops only the legend. The phone TX sheet keeps the default.
   */
  let { bare = false }: { bare?: boolean } = $props();
  const labelText = $derived(t('core.txMic.processing.label'));
</script>

{#if bare}
  <div class="tx-mic-processing is-bare" role="radiogroup" aria-label={labelText}
    data-testid="tx-mic-processing" {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txMicPath.id }}>
    {#each modes as option (option)}
      <label class="tx-mic-processing-row">
        <input
          type="radio"
          name={groupName}
          value={option}
          data-testid={`tx-mic-processing-${option}`}
          checked={mode === option}
          onchange={() => setTxMicProcessing(option)}
        />
        <span>{t(`core.txMic.processing.${option}`)}</span>
      </label>
    {/each}
    <p class="tx-mic-processing-help">{t('core.txMic.processing.help')}</p>
  </div>
{:else}
<fieldset class="tx-mic-processing" data-testid="tx-mic-processing" {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txMicPath.id }}>
  <legend>{labelText}</legend>
  {#each modes as option (option)}
    <label class="tx-mic-processing-row">
      <input
        type="radio"
        name={groupName}
        value={option}
        data-testid={`tx-mic-processing-${option}`}
        checked={mode === option}
        onchange={() => setTxMicProcessing(option)}
      />
      <span>{t(`core.txMic.processing.${option}`)}</span>
    </label>
  {/each}
  <p class="tx-mic-processing-help">{t('core.txMic.processing.help')}</p>
</fieldset>
{/if}

<style>
  .tx-mic-processing {
    margin: 8px 0 0;
    padding: 8px 0 0;
    border: 0;
    border-top: 1px solid var(--v2-border);
    color: var(--v2-text-primary, #fff);
    font-size: 12px;
  }
  legend {
    padding: 0;
    font-size: 11px;
    letter-spacing: 0.08em;
    color: var(--v2-text-dim);
  }
  /* The default (phone TX sheet) rows: 32px, gapped, with the small dim
     help. MOR-6325 review: the bare dialog variant below must override these,
     never replace them. */
  .tx-mic-processing-row {
    display: flex;
    align-items: center;
    gap: 8px;
    min-height: 32px;
  }
  .tx-mic-processing-help {
    margin: 4px 0 0;
    color: var(--v2-text-dim);
    font-size: 11px;
  }
  /* MOR-6325 bare: the dialog card carries the heading; the choices are rows
     of the card (one row each, separated by lines), the help a padded block.
     The phone TX sheet keeps the default above. */
  .tx-mic-processing.is-bare {
    margin: 0;
    padding: 0;
    border: 0;
    font-size: 14px;
    color: var(--ui-text);
  }
  .tx-mic-processing.is-bare .tx-mic-processing-row {
    display: flex;
    align-items: center;
    gap: 12px;
    min-height: 0;
    margin: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
    font-size: 15px;
    font-weight: 650;
    cursor: pointer;
  }
  .tx-mic-processing.is-bare .tx-mic-processing-row input {
    flex: none;
    width: 16px;
    height: 16px;
    margin: 0;
    accent-color: var(--ui-accent);
  }
  .tx-mic-processing.is-bare .tx-mic-processing-help {
    margin: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
    color: var(--ui-text-soft);
    font-size: 13px;
    line-height: 1.4;
  }
</style>

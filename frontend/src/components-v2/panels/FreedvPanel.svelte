<script lang="ts">
  import { onMount } from 'svelte';
  import { HardwareButton, StatusIndicator } from '$lib/Button';
  import { t } from '$lib/i18n';
  import {
    deriveFreedvProps, getFreedvHandlers, getRxDigitalVoiceWanted, subscribeRxDigitalVoiceWanted,
  } from '$lib/runtime/adapters/panel-adapters';

  // MOR-3139: FreeDV receive panel — the built-in local-extension panel
  // `LocalExtensionsHost` opens while FreeDV is on. Contents, top to
  // bottom: state badge, signal bars + quality word + SNR, the tune hint,
  // and the "Hear radio" toggle. No callsign yet, no technical data, no
  // explanatory paragraphs. Data and callbacks come from the adapter
  // layer (ADR 2026-04-12), the way ModePanel is wired — never from the
  // runtime barrel, audioManager or command modules directly.
  const freedvHandlers = getFreedvHandlers();
  let freedv = $derived(deriveFreedvProps());
  let dv = $derived(freedv.record);
  // MOR-7151: while FreeDV is on but the decoded receiver is off USB, the
  // signal rows give way to one amber line (USB stays verbatim, glossary).
  let radioNotUsb = $derived(freedv.radioNotUsb);

  type DvVisual = 'receiving' | 'weak' | 'nosignal' | 'overloaded';
  let visual: DvVisual = $derived(
    dv?.overloaded === true ? 'overloaded'
      : dv?.sync !== true ? 'nosignal'
        : (dv.snr_db ?? -1) >= 2 ? 'receiving' : 'weak',
  );
  // Bars while in sync: one bar per ~3 dB, and the first stays lit — a
  // synced decoder with nothing lit would read as "no signal" against the
  // WEAK badge above.
  let bars = $derived(dv?.sync === true ? Math.max(1, Math.min(5, Math.round((dv.snr_db ?? 0) / 3))) : 0);
  let inSync = $derived(dv?.sync === true);
  let goodSignal = $derived((dv?.snr_db ?? -1) >= 2);
  let snrText = $derived(dv?.snr_db == null ? '—' : String(dv.snr_db));
  let showTune = $derived(dv?.sync !== true && (dv?.tune_hint ?? 0) !== 0);
  let tuneUp = $derived((dv?.tune_hint ?? 0) > 0);

  let hearRadio = $state(false);
  onMount(() => {
    hearRadio = !getRxDigitalVoiceWanted();
    return subscribeRxDigitalVoiceWanted(() => {
      hearRadio = !getRxDigitalVoiceWanted();
    });
  });
  function toggleHearRadio(): void {
    hearRadio = !hearRadio;
    freedvHandlers.onToggleHearRadio();
  }

  /** Nudge the dial 30 Hz toward the signal through the frequency command. */
  function tuneTowardSignal(): void {
    freedvHandlers.onTuneTowardSignal();
  }
</script>

<div class="panel-body" data-testid="freedv-panel">
  <div class="freedv-state-row">
    {#if visual === 'receiving'}
      <StatusIndicator label={t('core.freedv.state.receiving')} title={t('core.freedv.state.receivingTitle')} color="green" active />
    {:else if visual === 'weak'}
      <StatusIndicator label={t('core.freedv.state.weakSignal')} title={t('core.freedv.state.weakSignalTitle')} color="amber" active />
    {:else if visual === 'overloaded'}
      <StatusIndicator label={t('core.freedv.state.overloaded')} title={t('core.freedv.state.overloadedTitle')} color="amber" active />
    {:else}
      <StatusIndicator label={t('core.freedv.state.noSignal')} title={t('core.freedv.state.noSignalTitle')} color="muted" active />
    {/if}
    {#if visual === 'weak'}
      <span class="freedv-sub">{t('core.freedv.state.weakHint')}</span>
    {/if}
  </div>

  {#if radioNotUsb}
    <div class="freedv-notusb">{t('core.freedv.notUsb')}</div>
  {:else}
    <div class="freedv-signal-row">
      <span class="freedv-bars" aria-hidden="true">
        {#each [0, 1, 2, 3, 4] as index}
          <span
            class="freedv-bar"
            class:freedv-bar-on={index < bars}
            class:freedv-bar-weak={index < bars && visual === 'weak'}
          ></span>
        {/each}
      </span>
      <span class="freedv-quality">
        {#if inSync}
          {goodSignal ? t('core.freedv.quality.good') : t('core.freedv.quality.weak')}
        {:else}
          —
        {/if}
      </span>
      {#if inSync}
        <span class="freedv-snr">{t('core.freedv.snr', { db: snrText })}</span>
      {/if}
    </div>
  {/if}

  {#if showTune && !radioNotUsb}
    <div class="freedv-tune-row">
      <span class="freedv-tune-hint">
        {tuneUp ? t('core.freedv.tune.higher') : t('core.freedv.tune.lower')}
      </span>
      {#if tuneUp}
        <HardwareButton
          indicator="edge-left" color="cyan"
          title={t('core.freedv.tune.upTitle')}
          onclick={tuneTowardSignal}
        >{t('core.freedv.tune.up')}</HardwareButton>
      {:else}
        <HardwareButton
          indicator="edge-left" color="cyan"
          title={t('core.freedv.tune.downTitle')}
          onclick={tuneTowardSignal}
        >{t('core.freedv.tune.down')}</HardwareButton>
      {/if}
    </div>
  {/if}

  <HardwareButton
    active={hearRadio}
    pressed={hearRadio}
    indicator="edge-left"
    color="cyan"
    title={t('core.freedv.hearRadioTitle')}
    onclick={toggleHearRadio}
  >{t('core.freedv.hearRadio')}</HardwareButton>
</div>

<style>
  .panel-body {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 7px 8px;
    color: var(--v2-text-primary);
  }
  .freedv-state-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 8px;
  }
  .freedv-sub {
    color: var(--v2-text-secondary);
    font-family: 'Roboto Mono', monospace;
    font-size: 11px;
  }
  .freedv-signal-row {
    display: flex;
    align-items: center;
    gap: 8px;
    min-height: 20px;
  }
  .freedv-bars {
    display: inline-flex;
    align-items: flex-end;
    gap: 2px;
  }
  .freedv-bar {
    width: 6px;
    border-radius: 1px;
    background: var(--v2-bg-input);
    border: 1px solid var(--v2-border);
  }
  .freedv-bar:nth-child(1) { height: 5px; }
  .freedv-bar:nth-child(2) { height: 8px; }
  .freedv-bar:nth-child(3) { height: 11px; }
  .freedv-bar:nth-child(4) { height: 14px; }
  .freedv-bar:nth-child(5) { height: 17px; }
  .freedv-bar-on {
    background: var(--v2-indicator-green);
    border-color: var(--v2-indicator-green);
  }
  .freedv-bar-on.freedv-bar-weak {
    background: var(--v2-indicator-amber);
    border-color: var(--v2-indicator-amber);
  }
  .freedv-quality {
    font-family: 'Roboto Mono', monospace;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--v2-text-secondary);
  }
  .freedv-snr {
    margin-left: auto;
    font-family: 'Roboto Mono', monospace;
    font-size: 11px;
    font-variant-numeric: tabular-nums;
    color: var(--v2-text-secondary);
  }
  .freedv-tune-row {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  /* MOR-7151: the off-USB warning — one short amber line where the signal
     rows would be. */
  .freedv-notusb {
    color: var(--v2-indicator-amber);
    font-size: 12px;
  }
  .freedv-tune-hint {
    color: var(--v2-text-secondary);
    font-size: 12px;
  }
</style>

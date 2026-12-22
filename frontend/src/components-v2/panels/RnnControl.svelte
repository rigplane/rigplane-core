<script lang="ts">
  import { HardwareButton } from '$lib/Button';
  import { getLocale, t } from '$lib/i18n';
  import { runtime } from '$lib/runtime/frontend-runtime';
  import {
    rxNoiseSuppression, RX_NOISE_SUPPRESSION_TAG, RX_NOISE_SUPPRESSION_SETTINGS_TAG,
  } from '$lib/audio/rx-noise-suppression';
  import { ValueControl } from '../controls/value-control';

  let { phone = false, position }: {
    phone?: boolean;
    position?: (anchor: HTMLElement | undefined) => string;
  } = $props();
  const settingsId = $props.id();
  let keys: HTMLDivElement | undefined = $state();
  let settingsOpen = $state(false);
  let caps = $derived(runtime.caps);
  let radio = $derived(runtime.state);
  let offered = $derived(caps?.capabilities.includes(RX_NOISE_SUPPRESSION_TAG));
  let configurable = $derived(caps?.capabilities.includes(RX_NOISE_SUPPRESSION_SETTINGS_TAG));
  let separated = $derived(caps?.capabilities.includes('lan_dual_rx_audio_routing')
    && ($rxNoiseSuppression.channels ?? 2) === 2);
  let focus = $derived(runtime.audioRouting?.focus ?? 'both');
  let voice = $derived.by(() => {
    if (separated) {
      return (focus !== 'sub' && isVoice('main')) || (focus !== 'main' && isVoice('sub'));
    }
    if (caps?.receivers === 1 || radio?.active === 'MAIN') return isVoice('main');
    return radio?.active === 'SUB' && isVoice('sub');
  });

  function isVoice(key: 'main' | 'sub'): boolean {
    const receiver = radio?.[key];
    const modeStatus = radio?.fieldStatus?.[`${key}.mode`];
    return typeof receiver?.mode === 'string'
      && (modeStatus === undefined || modeStatus.freshness === 'fresh')
      && caps?.modeFamilies?.voice?.includes(receiver.mode) === true
      && (receiver.dataMode === 0 || (receiver.dataMode == null && !caps?.dataModeCount));
  }

  let selected = $derived($rxNoiseSuppression.requested);
  let unavailable = $derived($rxNoiseSuppression.supported === false
    || ($rxNoiseSuppression.error !== null && $rxNoiseSuppression.error !== 'voice_mode_required'));
  let status = $derived.by(() => {
    const state = $rxNoiseSuppression;
    if (!state.active) return t('listening.noise.inactive');
    if (!voice || state.error === 'voice_mode_required') return t('core.dsp.voiceNr.voiceOnly');
    if (state.supported === false) return t('listening.noise.notIncluded');
    switch (state.error) {
      case 'codec_unsupported': return t('listening.noise.codecUnsupported');
      case 'sample_rate_unsupported': return state.sampleRate === null
        ? t('listening.noise.rateUnknown')
        : t('listening.noise.rateUnsupported', {
          rate: new Intl.NumberFormat(getLocale()).format(state.sampleRate / 1000),
        });
      case 'provider_error': return t('listening.noise.providerError');
      case 'unavailable': return t('listening.noise.unavailable');
    }
    if (state.error !== null) return t('listening.noise.unknown');
    if (state.pending) return t('listening.noise.pending');
    return t(state.applied ? 'listening.noise.on' : 'listening.noise.off');
  });

  const percent = (value: number): string => new Intl.NumberFormat(getLocale(), {
    style: 'percent', maximumFractionDigits: 0,
  }).format(value / 100);
</script>

<svelte:window onkeydown={(event) => {
  if (settingsOpen && event.key === 'Escape') {
    settingsOpen = false;
    keys?.querySelector<HTMLButtonElement>('[aria-expanded]')?.focus();
  }
}} onpointerdown={(event) => {
  if (settingsOpen && event.target instanceof Node && !keys?.contains(event.target)
    && !document.getElementById(settingsId)?.contains(event.target)) settingsOpen = false;
}} />

{#if offered}
  {@const title = voice ? t('listening.noise.hint') : t('core.dsp.voiceNr.voiceOnly')}
  {@const color = phone ? (selected && voice ? 'green' : 'muted') : 'cyan'}
  <div class="rnn-keys" class:phone bind:this={keys} title={title}>
    <HardwareButton
      active={voice && selected} pressed={selected}
      disabled={!voice || (!selected && unavailable)}
      indicator="edge-left" {color} {title}
      onclick={() => rxNoiseSuppression.setRequested(!selected)}
    >{t('listening.noise.label')}</HardwareButton>
    <HardwareButton
      compact={true} indicator="edge-left" active={settingsOpen} {color}
      title={t('core.dsp.voiceNr.settings')} ariaLabel={t('core.dsp.voiceNr.settings')}
      ariaExpanded={settingsOpen} ariaControls={settingsId}
      onclick={() => settingsOpen = !settingsOpen}
    >{settingsOpen ? '▴' : '▾'}</HardwareButton>
  </div>
  {#if settingsOpen}
    <div class="rnn-settings" class:popover={position !== undefined}
      id={settingsId} role="group" aria-label={t('core.dsp.voiceNr.settings')} style={position?.(keys)}>
      <div class="rnn-hint">{t('listening.noise.hint')}</div>
      {#if voice && configurable}
        <ValueControl
          label={t('core.dsp.voiceNr.strength')} value={$rxNoiseSuppression.settings.strength}
          min={0} max={100} step={1} renderer="hbar" variant="hardware-illuminated"
          accentColor="var(--v2-accent-cyan-alt)" displayFn={percent}
          onChange={(strength) => rxNoiseSuppression.setSettings({ strength })}
        />
        <ValueControl
          label={t('core.dsp.voiceNr.pauseSuppression')} value={$rxNoiseSuppression.settings.pauseSuppression}
          min={0} max={100} step={1} renderer="hbar" variant="hardware-illuminated"
          accentColor="var(--v2-accent-cyan-alt)"
          displayFn={(value) => value === 0 ? t('core.dsp.voiceNr.off') : percent(value)}
          onChange={(pauseSuppression) => rxNoiseSuppression.setSettings({ pauseSuppression })}
        />
      {/if}
      {#if !voice && !$rxNoiseSuppression.active}
        <div>{t('core.dsp.voiceNr.voiceOnly')}</div>
      {/if}
      <div class:yellow={!$rxNoiseSuppression.active} role="status">{status}</div>
      {#if $rxNoiseSuppression.storageFailed}
        <div role="status">{t('listening.noise.storageFailed')}</div>
      {/if}
    </div>
  {/if}
{/if}

<style>
  .rnn-keys {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 24px;
    gap: 2px;
    min-width: 0;
  }

  .rnn-keys.phone { grid-template-columns: minmax(0, 1fr) 44px; }
  .rnn-keys > :global(button) { min-width: 0; min-height: 34px; padding-inline: 2px; }
  .rnn-keys.phone > :global(button) { min-height: 44px; }
  .rnn-settings {
    grid-column: 1 / -1;
    padding: 6px;
    border: 1px solid var(--v2-border-subtle, rgba(255, 255, 255, .12));
    border-radius: 3px;
    color: var(--v2-text-subdued);
    font-family: 'Roboto Mono', monospace;
    font-size: 10px;
    line-height: 1.4;
  }

  .rnn-settings.popover {
    position: fixed;
    z-index: 10001;
    box-sizing: border-box;
    max-width: calc(100vw - 16px);
    padding: 8px;
    background: var(--v2-bg-darkest);
    border-color: var(--v2-border-darker);
    box-shadow: 0 10px 24px var(--v2-attenuator-shadow);
  }

  .rnn-hint { margin-bottom: 8px; }
  .yellow { color: var(--v2-accent-yellow, #facc15); }
</style>

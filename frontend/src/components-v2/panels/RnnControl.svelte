<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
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
  let offered = $derived(caps?.capabilities?.includes(RX_NOISE_SUPPRESSION_TAG));
  let configurable = $derived(caps?.capabilities?.includes(RX_NOISE_SUPPRESSION_SETTINGS_TAG));
  let separated = $derived(caps?.capabilities?.includes('lan_dual_rx_audio_routing')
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
  // MOR-1822: LIVE is already on and its channel is still connecting (no frame
  // of this request yet). The key's hint must not tell the operator to turn
  // LIVE on then — it says the channel is connecting instead. Both reads are
  // live store state, so the hint follows a LIVE press at once. An ended
  // attempt (refused, recovery gave up, or the close scheduled no retry) or
  // the station's retained restore failure is over: never connecting. A
  // recorded Core refusal (`supported === false`) likewise wins in the hint
  // chain below (MOR-5917): it is terminal knowledge about this build, not
  // a connection in progress.
  let restoreFailed = $derived(
    runtime.state?.audioReceive?.failure?.code === 'core_rx_restore_failed',
  );
  let connecting = $derived(runtime.audio.rxEnabled && !runtime.rxAudioStreaming
    && !runtime.audio.rxAttemptFailed && !restoreFailed);
  let problem = $derived.by(() => {
    const state = $rxNoiseSuppression;
    switch (state.error) {
      case null:
      case 'voice_mode_required': return null;
      case 'codec_unsupported': return t('listening.noise.codecUnsupported');
      case 'sample_rate_unsupported': return state.sampleRate === null
        ? t('listening.noise.rateUnknown')
        : t('listening.noise.rateUnsupported', {
          rate: new Intl.NumberFormat(getLocale()).format(state.sampleRate / 1000),
        });
      case 'provider_error': return t('listening.noise.providerError');
      case 'unavailable': return t('listening.noise.unavailable');
      default: return t('listening.noise.unknown');
    }
  });
  // The keys' floating title says what the key is; why it does nothing right
  // now is a second line under it. Only a failure takes a line of its own.
  let hint = $derived.by(() => {
    const about = t('listening.noise.hint');
    let state = '';
    if (!voice) state = t('core.dsp.voiceNr.voiceOnly');
    else if ($rxNoiseSuppression.supported === false) state = t('listening.noise.notIncluded');
    else if (connecting) state = t('core.statusbar.audio.connecting');
    else if (!$rxNoiseSuppression.active) state = t('listening.noise.inactive');
    // A key disabled by the stream itself cannot be pressed to show why.
    else if (!$rxNoiseSuppression.requested) state = problem ?? '';
    return state ? `${about}\n${state}` : about;
  });
  let failure = $derived.by(() => {
    const state = $rxNoiseSuppression;
    if (state.storageFailed) return t('listening.noise.storageFailed');
    if (!state.requested || !voice || state.supported === false) return null;
    return problem;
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
  {@const color = phone ? (selected && voice ? 'green' : 'muted') : 'cyan'}
  {@const title = phone ? undefined : hint}
  <div class="rnn-keys" class:phone class:alone={!configurable} bind:this={keys} {title}>
    <HardwareButton
      active={voice && selected} pressed={selected}
      disabled={!voice || (!selected && unavailable)}
      indicator="edge-left" {color} {title}
      onclick={() => rxNoiseSuppression.setRequested(!selected)}
    >{t('listening.noise.label')}</HardwareButton>
    {#if configurable}
      <HardwareButton
        compact={true} indicator="edge-left" active={settingsOpen} {color}
        title={t('core.dsp.voiceNr.settings')} ariaLabel={t('core.dsp.voiceNr.settings')}
        ariaExpanded={settingsOpen} ariaControls={settingsId}
        onclick={() => settingsOpen = !settingsOpen}
      >{settingsOpen ? '▴' : '▾'}</HardwareButton>
    {/if}
  </div>
  {#if failure}<div class="rnn-failure" role="status">{failure}</div>{/if}
  {#if settingsOpen && configurable}
    <div class="rnn-settings" class:popover={position !== undefined}
      id={settingsId} role="group" aria-label={t('core.dsp.voiceNr.settings')} style={position?.(keys)}>
      <ValueControl
        label={t('core.dsp.voiceNr.strength')} title={controlTooltip('rnnStrength')} value={$rxNoiseSuppression.settings.strength}
        min={0} max={100} step={1} renderer="hbar" variant="hardware-illuminated" disabled={!voice}
        accentColor="var(--v2-accent-cyan-alt)" displayFn={percent}
        onChange={(strength) => rxNoiseSuppression.setSettings({ strength })}
      />
      <ValueControl
        label={t('core.dsp.voiceNr.pauseSuppression')} title={controlTooltip('rnnPauses')} value={$rxNoiseSuppression.settings.pauseSuppression}
        min={0} max={100} step={1} renderer="hbar" variant="hardware-illuminated" disabled={!voice}
        accentColor="var(--v2-accent-cyan-alt)"
        displayFn={(value) => value === 0 ? t('core.dsp.voiceNr.off') : percent(value)}
        onChange={(pauseSuppression) => rxNoiseSuppression.setSettings({ pauseSuppression })}
      />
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
  .rnn-keys.alone { grid-template-columns: minmax(0, 1fr); }
  .rnn-keys > :global(button) { min-width: 0; min-height: 34px; padding-inline: 2px; }
  .rnn-keys.phone > :global(button) { min-height: 44px; }
  .rnn-settings {
    display: flex;
    flex-direction: column;
    gap: 8px;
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

  .rnn-failure { grid-column: 1 / -1; color: var(--v2-accent-yellow, #facc15); font: 10px/1.4 'Roboto Mono', monospace; }
</style>

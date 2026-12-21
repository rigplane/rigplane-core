<script module lang="ts">
  import { getLocale, t } from '$lib/i18n';
  import type { RxNoiseSuppressionState } from '$lib/audio/rx-noise-suppression';

  function listeningStatus(state: RxNoiseSuppressionState): string {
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
    if (!state.active) return t('listening.noise.inactive');
    if (state.pending) return t('listening.noise.pending');
    return t(state.applied ? 'listening.noise.on' : 'listening.noise.off');
  }
</script>

<script lang="ts">
  import { onDestroy } from 'svelte';
  import { rxNoiseSuppression } from '$lib/audio/rx-noise-suppression';
  import { HardwareButton } from '$lib/Button';
  import { ValueControl } from '../controls/value-control';
  import { normalizedPercentDisplay } from '../../primitives/scalar/value-control-core';
  import { finiteValue, valueText } from '../../primitives/reading-text';
  import { deriveRxAudioProps, getRxAudioHandlers } from '$lib/runtime/adapters/audio-adapter';
  import { getAfLevelControlFeedback } from '$lib/runtime/adapters/panel-adapters';
  import { RX_AF_LEVEL_MAX } from '$lib/audio/rx-player';
  import {
    createContinuousScalar,
    createHBarContinuousScalarPolicy,
  } from '../../primitives/scalar/continuous-scalar.svelte';
  import { buildMonitorOptions, formatMonitorStatus } from './audio-utils';
  import { getShortcutHint } from '../layout/shortcut-hints';
  import AudioRoutingControl from './AudioRoutingControl.svelte';

  let { listeningOnly = false }: { listeningOnly?: boolean } = $props();
  const listeningId = $props.id();
  const handlers = getRxAudioHandlers();
  let rxProps = $derived(deriveRxAudioProps());

  let options = $derived(buildMonitorOptions(rxProps.hasLiveAudio));
  let statusText = $derived(formatMonitorStatus(rxProps.monitorMode));
  const monitorShortcut = getShortcutHint('toggle_monitor');
  const afShortcut = getShortcutHint('adjust_af_level');
  let isMuted = $derived(rxProps.monitorMode === 'mute');
  let showDisconnected = $derived(
    rxProps.hasLiveAudio && rxProps.monitorMode === 'live' && !rxProps.isAudioConnected,
  );

  // MOR-1409 A12 (coordinator adjudication, Core #2317, comment 5246487510):
  // `hasAfLevel`/`hasLiveAudio` gate on capability presence only — a
  // connected receiver that has never reported `afLevel` (optional field,
  // local-monitor path) still passes the gate with `rxProps.afLevel === NaN`
  // (panel-props.ts no longer fabricates `?? 0.5`). `normalizedPercentDisplay`
  // (primitives/scalar/value-control-core.ts, not an A12 owner) has no NaN guard —
  // `Math.round(Math.max(0, Math.min(1, NaN)) * 100)` is `NaN`, rendering
  // the literal "NaN%". MOR-2668: an unread level renders '' (unlit LCD
  // segment) in HBarRenderer's reserved `.vc-value` box (MOR-2657), the
  // `TxAuxScalarHost.formatValue` shape — never a dash, never "NaN".
  // MOR-2910: the confirmed reading now arrives through the shared AF
  // command-feedback lane; this guard still owns the non-finite → '' mapping.
  function formatAfLevelDisplay(v: number): string {
    return valueText(finiteValue(v), afPercent);
  }

  // MOR-4210: in LIVE the slider is the browser volume (`rxProps.afLevel`),
  // which runs past 1 into makeup gain, so its range and percent readout go
  // to RX_AF_LEVEL_MAX. Outside LIVE it stays the radio's 0..1 AF level.
  let live = $derived(rxProps.monitorMode === 'live');
  const RADIO_AF_DOMAIN = { min: 0, max: 1, step: 0.01, defaultValue: null, fineStepDivisor: 10 } as const;
  const BROWSER_AF_DOMAIN = { ...RADIO_AF_DOMAIN, max: RX_AF_LEVEL_MAX } as const;
  function afPercent(v: number): string {
    return live ? `${Math.round(Math.max(0, Math.min(RX_AF_LEVEL_MAX, v)) * 100)}%` : normalizedPercentDisplay(v);
  }

  // MOR-2910: the AF level rides the shared command-feedback scalar —
  // requested/confirmed/error through the binding, dispatch through the
  // shared hbar policy. The mute gate stays the panel's own `enabled`.
  let afLevelFeedback = $derived(getAfLevelControlFeedback());
  const afLevelBinding = createContinuousScalar(
    () => live ? {
      evidence: 'reading', ownerKey: 'rx-audio-panel-af:browser-volume',
      reading: Number.isFinite(rxProps.afLevel)
        ? { status: 'known', value: rxProps.afLevel } : { status: 'unknown' },
      domain: BROWSER_AF_DOMAIN,
      enabled: Number.isFinite(rxProps.afLevel),
      request: handlers.onAfLevelChange,
    } : {
      evidence: 'command-feedback', feedback: afLevelFeedback, command: 'set_af_level',
      domain: RADIO_AF_DOMAIN,
      enabled: !isMuted && afLevelFeedback.availability === 'available',
      request: handlers.onAfLevelChange,
    },
    createHBarContinuousScalarPolicy({
      preview: 'optimistic', debounceMs: 50, describeTarget: afPercent,
    }),
  );
  const feedbackIntegratedControl = { 'feedback-policy': 'feedback-integrated' } as const;

  onDestroy(() => {
    afLevelBinding.destroy();
  });
</script>

{#snippet listeningSwitch(state: RxNoiseSuppressionState, id: string)}
  <div class="listening-noise">
    <label>
      <input
        type="checkbox"
        role="switch"
        checked={state.requested}
        disabled={!state.requested && (state.supported === false || state.error !== null)}
        aria-describedby={`${id}-hint ${id}-status`}
        onchange={(event) => rxNoiseSuppression.setRequested(event.currentTarget.checked)}
      />
      {t('listening.noise.label')}
    </label>
    <span id={`${id}-hint`}>{t('listening.noise.hint')}</span>
    <span id={`${id}-status`} role="status">{listeningStatus(state)}</span>
    {#if state.storageFailed}<span role="status">{t('listening.noise.storageFailed')}</span>{/if}
  </div>
{/snippet}

{#if listeningOnly}
  {@render listeningSwitch($rxNoiseSuppression, listeningId)}
{:else if rxProps.hasAfLevel || rxProps.hasLiveAudio}
    <div class="panel-body">
      <div class="button-group">
        {#each options as option}
          <HardwareButton
            active={rxProps.monitorMode === option.value}
            indicator="edge-left"
            color="cyan"
            title={monitorShortcut}
            onclick={() => handlers.onMonitorModeChange(option.value as string)}
          >
            {option.label}
          </HardwareButton>
        {/each}
      </div>
      <ValueControl
        {...feedbackIntegratedControl}
        label="AF Level"
        binding={afLevelBinding}
        renderer="hbar"
        displayFn={formatAfLevelDisplay}
        accentColor="var(--v2-accent-cyan-alt)"
        shortcutHint={afShortcut}
        title={afShortcut}
        variant="hardware-illuminated"
      />
      <div class="output-indicator" class:audio-disconnected={showDisconnected}>
        {#if showDisconnected}{t('core.overlay.audioLinkLost')}{:else}{statusText}{/if}
      </div>
      {#if rxProps.hasLiveAudio}
        {@render listeningSwitch($rxNoiseSuppression, listeningId)}
      {/if}
      {#if rxProps.hasAudioRouting}
        <AudioRoutingControl />
      {/if}
    </div>
{/if}

<style>
  .listening-noise {
    display: grid;
    gap: 4px;
    color: var(--v2-text-muted);
    font-size: 0.75rem;
  }

  .listening-noise label {
    display: flex;
    align-items: center;
    gap: 4px;
    color: var(--v2-text);
  }

  .panel-body {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 7px 8px;
  }

  .button-group {
    display: flex;
    gap: 4px;
  }

  .button-group > :global(button) {
    flex: 1 1 0;
    min-width: 0;
  }

  .output-indicator {
    color: var(--v2-text-muted);
    font-family: 'Roboto Mono', monospace;
    font-size: 9px;
    letter-spacing: 0.04em;
    text-align: center;
  }

  .output-indicator.audio-disconnected {
    color: var(--v2-accent-yellow, #facc15);
  }
</style>

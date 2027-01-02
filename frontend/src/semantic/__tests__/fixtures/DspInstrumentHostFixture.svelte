<script lang="ts">
  import type { FiniteControlAppearance, FiniteRendererContext } from '../../../primitives/control-instruments/control-instrument-renderer.svelte';
  import DspInstrumentHost from '../../DspInstrumentHost.svelte';
  import DspSurface, { type DspLevelField } from '../../DspSurface.svelte';
  import type { DspFiniteChoiceValue, DspFiniteHandles,
    DspNotchMode, DspSettingsPanel, DspToggleField } from '../../dsp-instruments';
  import type { RadioViewModel } from '../../radio-view-model';

  interface Props {
    view: RadioViewModel;
    presentation?: 'grouped' | 'independent' | 'standard' | 'repeated';
    agcLabels?: Record<string, string>;
    nbLevelMax?: number;
    nbLevelPercent?: boolean;
    pendingNb?: boolean | null;
    pendingNr?: boolean | null;
    pendingNotch?: DspNotchMode | null;
    pendingAgcMode?: number | null;
    settingsPanel?: DspSettingsPanel | null;
    finiteAppearance?: FiniteControlAppearance<DspFiniteChoiceValue>;
    rendererContext?: FiniteRendererContext | null;
    onToggle?: (field: DspToggleField, next: boolean) => void;
    onLevelChange?: (field: DspLevelField, value: number) => void;
    onNotchModeChange?: (mode: DspNotchMode) => void;
    onAgcModeChange?: (mode: number) => void;
    onOpenSettings?: (panel: DspSettingsPanel | null) => void;
  }
  let {
    view, presentation = 'grouped', agcLabels = {}, nbLevelMax = 255,
    nbLevelPercent = false, pendingNb = null, pendingNr = null, pendingNotch = null,
    pendingAgcMode = null, settingsPanel = null,
    finiteAppearance, rendererContext = null,
    onToggle, onLevelChange, onNotchModeChange, onAgcModeChange, onOpenSettings,
  }: Props = $props();
  let selection = $derived(finiteAppearance === undefined
    ? {} : { finiteAppearance, rendererContext });
</script>

<DspInstrumentHost
  {view} {agcLabels} {pendingNb} {pendingNr} {pendingNotch} {pendingAgcMode}
  {settingsPanel} {onToggle}
  {onNotchModeChange} {onAgcModeChange} {onOpenSettings} {...selection}
>
  {#snippet children(handles: DspFiniteHandles)}
    {#key presentation}
      {#if presentation === 'grouped'}
        <DspSurface {view} finiteHandles={handles} {onLevelChange} />
      {:else if presentation === 'standard'}
        <section data-testid="standard-dsp-composition">
          <div data-slot="compact">
            {#if handles.compactNb}{@render handles.compactNb()}{/if}{#if handles.compactNr}{@render handles.compactNr()}{/if}
            {#if handles.compactManualNotch}{@render handles.compactManualNotch()}{/if}{#if handles.compactAutoNotch}{@render handles.compactAutoNotch()}{/if}
          </div>
          <div data-slot="agc">{@render handles.agcMode(true)}</div>
        </section>
      {:else if presentation === 'repeated'}
        <section data-testid="repeated-dsp-composition">
          <div data-slot="nr-a">{@render handles.nrActive()}</div>
          <div data-slot="nr-b">{@render handles.nrActive()}</div>
          {#if handles.compactNr}<div data-slot="nr-compact-a">{@render handles.compactNr()}</div>{/if}
          {#if handles.compactNr}<div data-slot="nr-compact-b">{@render handles.compactNr()}</div>{/if}
          <div data-slot="nb-a">{@render handles.nbActive()}</div>
          <div data-slot="nb-b">{@render handles.nbActive()}</div>
          {#if handles.compactNb}<div data-slot="nb-compact-a">{@render handles.compactNb()}</div>{/if}
          {#if handles.compactNb}<div data-slot="nb-compact-b">{@render handles.compactNb()}</div>{/if}
          <div data-slot="notch-a">{@render handles.notchMode()}</div>
          <div data-slot="notch-b">{@render handles.notchMode()}</div>
          {#if handles.compactManualNotch}<div data-slot="notch-compact-a">{@render handles.compactManualNotch()}</div>{/if}
          {#if handles.compactManualNotch}<div data-slot="notch-compact-b">{@render handles.compactManualNotch()}</div>{/if}
          {#if handles.compactAutoNotch}<div data-slot="auto-notch-compact-a">{@render handles.compactAutoNotch()}</div>{/if}
          {#if handles.compactAutoNotch}<div data-slot="auto-notch-compact-b">{@render handles.compactAutoNotch()}</div>{/if}
          <div data-slot="agc-a">{@render handles.agcMode()}</div>
          <div data-slot="agc-b">{@render handles.agcMode()}</div>
        </section>
      {:else}
        <section data-testid="independent-dsp-composition">
          <div data-slot="toggles">{@render handles.nrActive()}{@render handles.nbActive()}</div>
          <div data-slot="notch">{@render handles.notchMode()}</div>
          <div data-slot="agc">{@render handles.agcMode()}</div>
        </section>
      {/if}
    {/key}
  {/snippet}
</DspInstrumentHost>

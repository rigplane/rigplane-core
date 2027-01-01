<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { CAPABILITY_ATTRIBUTE, CAPABILITY_DATA_KEY, TRANSMIT_CAPABILITIES } from '$lib/transmit-capabilities';
  import { HardwareButton } from '$lib/Button';
  import { getShortcutHint } from '../layout/shortcut-hints';
  import {
    deriveModeProps, getModeHandlers, getModeArmed, getDataModeArmed,
  } from '$lib/runtime/adapters/panel-adapters';
  import {
    FREEDV_MODE_LABEL, effectiveMode, hasDigitalVoice, withFreeDvMode,
  } from '$lib/radio/digital-voice';
  import { runtime } from '$lib/runtime';
  import { t } from '$lib/i18n';

  const handlers = getModeHandlers();
  let p = $derived(deriveModeProps());
  // MOR-1519: the freshest in-flight `set_mode` target, DISPLAY ONLY (see
  // `panel-adapters.ts`'s ARMED-SIGNAL CONTRACT). `active` above stays the
  // sole selection source — armed only marks the button the pending command
  // is racing toward, it never substitutes for the confirmed reading.
  //
  // KNOWN BOUND: this reads `runtime.state.active` (via `getModeArmed`), the
  // same receiver split `deriveModeProps`'s `activeRx(state)` uses. During
  // the focus-echo window `onModeChange`'s `knownActiveReceiver('mode',
  // consumePendingFocus() ?? undefined)` (`panel-commands.ts`) can dispatch
  // to a DIFFERENT receiver than `state.active` currently reports — the
  // command lands against a receiver `getModeArmed` isn't watching, so armed
  // degrades to no-feedback for that click. Same staleness class
  // `currentMode` above already has (both read the stale `state.active`
  // split); not fixed here.
  let armed = $derived(getModeArmed());
  const pendingModeIdBase = $props.id();

  // MOR-1536: DATA mode's own armed fact (`set_data_mode`) — a DIFFERENT
  // intent than MODE's `set_mode` above; a mode change and a data-mode
  // change can be in flight at once and must not be conflated (see
  // `getDataModeArmed`'s doc comment, `panel-adapters.ts`). `dataMode`
  // below stays the confirmed selection source, independent of armed.
  let dataModeArmed = $derived(getDataModeArmed());
  const dataModeIdBase = `${pendingModeIdBase}-dataMode`;

  // Destructure for template readability
  let currentMode = $derived(p.currentMode);
  // MOR-2978: `''` is the unread sentinel (MOR-2673) — the mode keys expose
  // the confirmed selection and stay disabled until a mode is observed.
  let modeKnown = $derived(currentMode !== '');
  let modes = $derived(p.modes);
  let dataMode = $derived(p.dataMode);
  let dataModeKnown = $derived(dataMode !== null);
  let hasDataMode = $derived(p.hasDataMode);
  let dataModeCount = $derived(p.dataModeCount ?? 0);
  let dataModeLabels = $derived(p.dataModeLabels ?? { '0': 'OFF', '1': 'D1', '2': 'D2', '3': 'D3' });
  // MOR-616: MOD-input source of the active DATA group (null until read).
  let modInputSource = $derived(p.modInputSource ?? null);
  let modInputChoices = $derived(p.modInputChoices ?? []);
  let hasModInput = $derived(p.hasModInput ?? false);
  const onModeChange = handlers.onModeChange;
  const onDataModeChange = handlers.onDataModeChange;
  const onModInputChange = handlers.onModInputChange;

  // Canonical display order — covers both IC-7610 and Yaesu naming conventions.
  const modeOrder = [
    'USB', 'LSB',
    'CW', 'CW-R', 'CW-U', 'CW-L',       // IC-7610: CW/CW-R, Yaesu: CW-U/CW-L
    'RTTY', 'RTTY-R', 'RTTY-L', 'RTTY-U', // IC-7610: RTTY/RTTY-R, Yaesu: RTTY-L/RTTY-U
    'PSK', 'PSK-R',
    'DATA-U', 'DATA-L', 'DATA-FM', 'DATA-FM-N',
    'AM', 'AM-N', 'FM', 'FM-N',
    'C4FM-DN', 'C4FM-VW',
  ];

  let orderedModes = $derived(modeOrder.filter((mode) => modes.includes(mode)));
  let extraModes = $derived(modes.filter((mode) => !modeOrder.includes(mode)));
  // MOR-3139: the FreeDV cell comes from the one shared helper every mode
  // list uses (`$lib/radio/digital-voice`) — never a per-layout copy. It
  // sits third, after the first two voice modes, without moving any other
  // row; without the capability the list is exactly today's.
  let dvHas = $derived(hasDigitalVoice(runtime.caps));
  // While FreeDV is on the lit cell is FreeDV, not the radio's USB readback.
  let displayMode = $derived(effectiveMode(currentMode, runtime.state));
  let visibleModes = $derived(withFreeDvMode([...orderedModes, ...extraModes], dvHas));
  let topModes = $derived(dvHas ? visibleModes.slice(0, 3) : []);
  let restModes = $derived(dvHas ? visibleModes.slice(3) : visibleModes);
  let dataOptions = $derived(
    Array.from({ length: Math.max(0, dataModeCount) + 1 }, (_, index) => ({
      value: index,
      label: dataModeLabels[String(index)] ?? (index === 0 ? 'OFF' : `D${index}`),
    })),
  );

  function modeShortcut(mode: string): string | null {
    return getShortcutHint('mode_select', (binding) => binding.params?.mode === mode);
  }

  const dataShortcut = getShortcutHint('cycle_data_mode');
</script>

{#snippet modeCell(mode: string)}
  {@const isArmed = armed.armed && armed.value === mode}
  {@const armedId = `${pendingModeIdBase}-${mode}`}
  <!-- MOR-1519: `data-armed` is the structural marker of the generic
       armed signal (`panel-adapters.ts`'s ARMED-SIGNAL CONTRACT),
       rendered by `ControlButton` ON the `<button>` itself (never a
       wrapper — a wrapper can't be targeted by an attribute selector
       and inherited `font-style` is beaten by the UA button
       stylesheet). Never presented as confirmed: `active` below reads
       ONLY `displayMode` (the confirmed reading, FreeDV while the
       decoder is on), independent of `armed`. -->
  <HardwareButton
    active={displayMode === mode}
    pressed={modeKnown ? displayMode === mode : undefined}
    disabled={!modeKnown}
    indicator="edge-left"
    color="cyan"
    title={mode === FREEDV_MODE_LABEL ? controlTooltip('freedvMode') : controlTooltip('mode', null, modeShortcut(mode))}
    shortcutHint={mode === FREEDV_MODE_LABEL ? undefined : modeShortcut(mode)}
    armed={isArmed}
    describedBy={isArmed ? armedId : undefined}
    onclick={() => onModeChange(mode)}
  >
    {mode}
  </HardwareButton>
  {#if isArmed}
    <span id={armedId} class="sr-only">{t('core.modePanel.pendingAnnouncement')}</span>
  {/if}
{/snippet}

<div class="panel-body" data-mode-panel="true" data-highlight={undefined}>
    {#if dvHas}
      <!-- MOR-3139: FreeDV is the third cell of the top row, beside USB and
           LSB — three equal cells in this row only. Every other button stays
           exactly where it is today. -->
      <div class="mode-grid mode-grid-top">
        {#each topModes as mode}
          {@render modeCell(mode)}
        {/each}
      </div>
    {/if}
    <div class="mode-grid">
      {#each restModes as mode}
        {@render modeCell(mode)}
      {/each}
    </div>

    {#if hasDataMode && dataOptions.length === 2}
      {@const dataArmedId = `${dataModeIdBase}-toggle`}
      <HardwareButton
        active={(dataMode ?? 0) > 0}
        pressed={dataMode === null ? undefined : dataMode > 0}
        disabled={!dataModeKnown}
        indicator="edge-left"
        color="red"
        title={controlTooltip('dataMode', null, dataShortcut)}
        shortcutHint={dataShortcut}
        armed={dataModeArmed.armed}
        describedBy={dataModeArmed.armed ? dataArmedId : undefined}
        onclick={() => onDataModeChange(dataMode !== null && dataMode > 0 ? 0 : 1)}
        data={{ [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.txSettings.id }}
      >
        DATA
      </HardwareButton>
      {#if dataModeArmed.armed}
        <span id={dataArmedId} class="sr-only">{t('core.modePanel.dataMode.pendingAnnouncement')}</span>
      {/if}
    {:else if hasDataMode && dataOptions.length > 2}
      <div class="section-label">DATA</div>
      <div class="data-grid">
        {#each dataOptions as option}
          {@const isDataArmed = dataModeArmed.armed && dataModeArmed.value === option.value}
          {@const dataArmedId = `${dataModeIdBase}-${option.value}`}
          <HardwareButton
            active={(dataMode ?? 0) === option.value}
            pressed={dataMode === null ? undefined : dataMode === option.value}
            disabled={!dataModeKnown}
            indicator="edge-left"
            color="cyan"
            title={controlTooltip('dataMode', null, dataShortcut)}
            shortcutHint={dataShortcut}
            armed={isDataArmed}
            describedBy={isDataArmed ? dataArmedId : undefined}
            onclick={() => onDataModeChange(option.value)}
            data={{ [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.txSettings.id }}
          >
            {option.label}
          </HardwareButton>
          {#if isDataArmed}
            <span id={dataArmedId} class="sr-only">{t('core.modePanel.dataMode.pendingAnnouncement')}</span>
          {/if}
        {/each}
      </div>
    {/if}

    {#if hasModInput}
      <!-- MOR-616: MOD-input source of the active DATA group (DATA OFF/D1/D2/D3).
           Tracks front-panel changes via the backend readback; selecting a
           source emits the matching set_data*_mod_input command. -->
      <div class="mod-input-row">
        <span class="section-label">{t('core.modePanel.modInputLabel')}</span>
        <select
          class="mod-input-select"
          data-testid="mod-input-select"
          {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txSettings.id }}
          aria-label={t('core.modePanel.modInputAria')}
          title={controlTooltip('modInput')}
          value={modInputSource === null ? '' : String(modInputSource)}
          disabled={modInputSource === null}
          onchange={(e) => onModInputChange(Number(e.currentTarget.value))}
        >
          {#if modInputSource === null}
            <!-- MOR-2659: an unread mod-input renders a blank, unlit choice —
                 empty text, never a dash (PR #3733 FilterInstrumentHost
                 precedent). The select's grid/flex row keeps its width. -->
            <option value="" disabled selected></option>
          {/if}
          {#each modInputChoices as option (option.value)}
            <option value={String(option.value)}>{option.label}</option>
          {/each}
        </select>
      </div>
    {/if}
  </div>

<style>
  .panel-body {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 7px 8px;
  }

  .mode-grid,
  .data-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 4px;
  }

  /* MOR-3139: the FreeDV top row — three equal cells (USB, LSB, FreeDV).
     Every other row keeps the two-column grid above. */
  .mode-grid-top {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  /* MOR-1519/MOR-1536: the `data-armed` visual channel (opacity + underline)
     used to live here as a per-panel `:global(...)` rule. It is now the
     shared seat at `$lib/Button/control-button-armed.css` (imported once by
     `ControlButton.svelte`, the element that actually renders
     `data-armed`) so every later `ControlButton`/`HardwareButton` consumer
     gets it for free instead of re-authoring a copy per panel. */

  .section-label {
    color: var(--v2-text-dim);
    font-family: 'Roboto Mono', monospace;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.08em;
  }

  .mode-grid > :global(button),
  .data-grid > :global(button) {
    min-width: 0;
  }

  /* MOR-1519 — same convention as `DspSurface.svelte`'s `.sr-only`: visually
     hidden, `position: absolute` removes it from the `.mode-grid` flow so it
     never consumes a grid cell. */
  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }

  .mod-input-row {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .mod-input-select {
    flex: 1;
    min-width: 0;
    background: var(--v2-bg-input, #111);
    color: var(--v2-text-primary, #ddd);
    border: 1px solid var(--v2-border, #333);
    border-radius: 3px;
    font-family: 'Roboto Mono', monospace;
    font-size: 11px;
    padding: 3px 4px;
  }

  </style>

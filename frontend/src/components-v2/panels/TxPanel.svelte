<script lang="ts">
  import { CAPABILITY_ATTRIBUTE, CAPABILITY_DATA_KEY, TRANSMIT_CAPABILITIES, UNKEY_ATTRIBUTE } from '$lib/transmit-capabilities';
  import { getContext, onDestroy, untrack } from 'svelte';
  import {
    TX_AUDIO_SETTINGS_CONTEXT, type OpenTxAudioSettings, type TxAuxScalarHandles, type TxAuxScalarPresentation,
  } from '../../semantic/tx-aux-scalar';
  import type { TxAuxFiniteHandles } from '../../semantic/tx-aux-finite';
  import { HardwareButton } from '$lib/Button';
  import { ValueControl } from '../controls/value-control';
  import { rawToPercentDisplay, rfPowerDisplay, validRfPowerScale } from '../../primitives/scalar/value-control-core';
  import { finiteValue, valueText } from '../../primitives/reading-text';
  import { txStatusColor } from './tx-utils';
  import {
    deriveTxProps,
    getRfPowerControlFeedback,
    getTxAuxControlFeedback,
    getTxHandlers,
  } from '$lib/runtime/adapters/panel-adapters';
  import {
    createContinuousScalar,
    createHBarContinuousScalarPolicy,
    type ContinuousScalarBinding,
  } from '../../primitives/scalar/continuous-scalar.svelte';
  import type {
    HBarIssuedStatusPresentation,
    HBarIssuedStatusSnapshot,
  } from '../controls/value-control/skin';
  import { getManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
  import { runtime } from '$lib/runtime';
  import { createManagedTxGesture, createPttHold } from '../wiring/managed-tx-gesture';
  import { faultMessage, txClaim } from '../../semantic/rx-tx-surface';
  import { t } from '$lib/i18n';
  import { controlTooltip, type ControlTooltipName } from '$lib/i18n/control-tooltip';
  import ModInputTxWarning from './ModInputTxWarning.svelte';
  import ManagedTotControl from '../controls/ManagedTotControl.svelte';

  // The microphone controls live in exactly one place per layout (the desktop
  // Settings transmit section, the phone TX sheet). This dialog links there
  // instead of mounting them again.
  const openTxAudioSettings = getContext<OpenTxAudioSettings | undefined>(TX_AUDIO_SETTINGS_CONTEXT);

  const levelPresentation = (label: string): TxAuxScalarPresentation => ({
    form: 'hbar', showLabel: true, showValue: true,
    variant: 'hardware-illuminated', label, showDisabledReason: true,
  });

  let {
    showManagedTotControl = false,
    suppressModInputTxWarning = false,
    scalarHandles, finiteHandles,
  }: { showManagedTotControl?: boolean; suppressModInputTxWarning?: boolean;
    scalarHandles?: TxAuxScalarHandles; finiteHandles?: TxAuxFiniteHandles } = $props();

  const handlers = getTxHandlers();
  let p = $derived(deriveTxProps());

  let atuActive = $derived(p.atuActive);
  let atuTuning = $derived(p.atuTuning);
  let voxActive = $derived(p.voxActive);
  let compActive = $derived(p.compActive);
  let compLevel = $derived(p.compLevel);
  let monActive = $derived(p.monActive);
  let monLevel = $derived(p.monLevel);
  const onRfPowerChange = handlers.onRfPowerChange;
  const onMicGainChange = handlers.onMicGainChange;
  const onAtuToggle = handlers.onAtuToggle;
  const onAtuTune = handlers.onAtuTune;
  const onVoxToggle = handlers.onVoxToggle;
  const onCompToggle = handlers.onCompToggle;
  const onCompLevelChange = handlers.onCompLevelChange;
  const onMonToggle = handlers.onMonToggle;
  const onMonLevelChange = handlers.onMonLevelChange;
  const onDriveGainChange = handlers.onDriveGainChange;

  let tuneButtonColor = $derived(txStatusColor(atuActive, atuTuning));
  let showTx = $derived(p.hasTx);
  let showTuner = $derived(p.hasTuner);
  let showMon = $derived(p.hasMonitor);
  // MOR-2979: VOX/COMP stay rendered on capability (`hasVox`/`hasComp`,
  // like `ModeProps.hasDataMode`) — the keys expose the confirmed on/off
  // and stay disabled until observed, same seam as #3927's choice keys.
  let showVox = $derived(p.hasVox ?? (p.voxAvailable ?? true));
  let showComp = $derived(p.hasComp ?? (p.compAvailable ?? true));
  let atuKnown = $derived(p.atuAvailable ?? true);
  let voxKnown = $derived(p.voxAvailable ?? true);
  let compKnown = $derived(p.compAvailable ?? true);
  let monKnown = $derived(p.monAvailable ?? true);
  let rfPowerAvailable = $derived(p.rfPowerAvailable ?? true);
  let micGainAvailable = $derived(p.micGainAvailable ?? true);
  let compLevelAvailable = $derived(p.compLevelAvailable ?? true);
  let monLevelAvailable = $derived(p.monLevelAvailable ?? true);
  let driveGainAvailable = $derived(p.driveGainAvailable ?? true);

  let micGainFeedback = $derived(getTxAuxControlFeedback('micGain'));
  let driveGainFeedback = $derived(getTxAuxControlFeedback('driveGain'));
  let compLevelFeedback = $derived(getTxAuxControlFeedback('compressorLevel'));
  let monLevelFeedback = $derived(getTxAuxControlFeedback('monitorGain'));
  // MOR-2910: RF power rides the shared normalized lane like its four raw
  // siblings — requested/confirmed/error through the binding below.
  let rfPowerFeedback = $derived(getRfPowerControlFeedback());
  // MOR-2658: unread is an empty reserved slot — never the '—' placeholder,
  // and never a '%' without its number. The renderer (HBarRenderer) calls
  // this with Number.NaN for an unread value.
  const rawTxLevelDisplay = (value: number): string =>
    valueText(finiteValue(value), rawToPercentDisplay);
  // MOR-2658: a non-finite RF power renders EMPTY in its reserved slot —
  // never the literal `NaN%`. The renderer calls this with Number.NaN for
  // an unread value (MOR-2910 closed the deferred A12 rfPower fix by
  // binding the lane: no confirmed reading claims a slider position).
  const rfPowerLabel = (value: number): string =>
    valueText(finiteValue(value), (level) => rfPowerDisplay(level, p.rfPowerScale));
  const txLevelPolicy = () => createHBarContinuousScalarPolicy({
    preview: 'optimistic', debounceMs: 50, describeTarget: rawToPercentDisplay,
  });
  const rfPowerPolicy = () => createHBarContinuousScalarPolicy({
    preview: 'optimistic', debounceMs: 50, describeTarget: (level: number) => rfPowerDisplay(level, p.rfPowerScale),
  });
  const micGainBinding = createContinuousScalar(
    () => ({
      evidence: 'command-feedback', feedback: micGainFeedback, command: 'set_mic_gain',
      domain: { min: 0, max: 255, step: 1, defaultValue: null, fineStepDivisor: 10 },
      enabled: micGainAvailable, request: onMicGainChange,
    }),
    txLevelPolicy(),
  );
  const driveGainBinding = createContinuousScalar(
    () => ({
      evidence: 'command-feedback', feedback: driveGainFeedback, command: 'set_drive_gain',
      domain: { min: 0, max: 255, step: 1, defaultValue: null, fineStepDivisor: 10 },
      enabled: driveGainAvailable, request: onDriveGainChange,
    }),
    txLevelPolicy(),
  );
  const compLevelBinding = createContinuousScalar(
    () => ({
      evidence: 'command-feedback', feedback: compLevelFeedback, command: 'set_compressor_level',
      domain: { min: 0, max: 255, step: 1, defaultValue: null, fineStepDivisor: 10 },
      enabled: compLevelAvailable, request: onCompLevelChange,
    }),
    txLevelPolicy(),
  );
  const monLevelBinding = createContinuousScalar(
    () => ({
      evidence: 'command-feedback', feedback: monLevelFeedback, command: 'set_monitor_gain',
      domain: { min: 0, max: 255, step: 1, defaultValue: null, fineStepDivisor: 10 },
      enabled: monLevelAvailable, request: onMonLevelChange,
    }),
    txLevelPolicy(),
  );
  const rfPowerBinding = createContinuousScalar(
    () => ({
      evidence: 'command-feedback', feedback: rfPowerFeedback, command: 'set_rf_power',
      domain: { min: 0, max: validRfPowerScale(p.rfPowerScale).max, step: 0.01, defaultValue: null, fineStepDivisor: 10 },
      enabled: rfPowerAvailable, request: onRfPowerChange,
    }),
    rfPowerPolicy(),
  );

  type TxLevelLane = 'rfPower' | 'micGain' | 'driveGain' | 'compressorLevel' | 'monitorGain';
  let issuedStatusText = $state<Record<TxLevelLane, string | null>>({
    rfPower: null, micGain: null, driveGain: null, compressorLevel: null, monitorGain: null,
  });
  function formatIssuedStatus({ view, announcement }: Readonly<HBarIssuedStatusSnapshot>): string {
    return view.error === null
      ? announcement.message
      : `${announcement.message.replace(/[.!?]$/, '')}: ${view.error}`;
  }
  function issuedStatusPresentation(lane: TxLevelLane): Readonly<HBarIssuedStatusPresentation> {
    return {
      get text() { return issuedStatusText[lane]; },
      format: formatIssuedStatus,
      accept(text) { issuedStatusText[lane] = text; },
    };
  }
  const micGainStatus = issuedStatusPresentation('micGain');
  const rfPowerStatus = issuedStatusPresentation('rfPower');
  const driveGainStatus = issuedStatusPresentation('driveGain');
  const compLevelStatus = issuedStatusPresentation('compressorLevel');
  const monLevelStatus = issuedStatusPresentation('monitorGain');
  function consumeHiddenStatus(
    binding: ContinuousScalarBinding,
    presentation: Readonly<HBarIssuedStatusPresentation>,
  ): void {
    const view = binding.view;
    if (view.evidence !== 'command-feedback') return;
    const announcement = view.presentation.politeAnnouncement;
    if (announcement !== null) {
      presentation.accept(untrack(() => presentation.format({ view, announcement })));
    } else if (view.feedback.transitionId === null) {
      presentation.accept(null);
    }
  }
  const feedbackIntegratedControl = { 'feedback-policy': 'feedback-integrated' } as const;

  // Gesture timing is local; all displayed TX truth comes from the server snapshot.
  const tx = getManagedAppTxController();
  let txState = $state.raw(tx.snapshot());
  const stopWatchingTx = tx.subscribe((next) => { txState = next; });
  const ptt = createManagedTxGesture(
    {
      latched: () => { const s = tx.snapshot(); return s.fresh && s.intent === 'latched'; },
      transmitAvailable: () => tx.snapshot().fresh,
      latchAllowed: () => runtime.pttStyle !== 'momentary',
    },
    { pttOn: tx.pttOn, pttOff: tx.pttOff, transmitOn: tx.transmitOn, forceOff: tx.forceOff },
    {
      schedule: (callback, ms) => setTimeout(callback, ms),
      cancel: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
    },
  );
  const pttHold = createPttHold({
    press: (at?: number) => ptt.down(at), release: (at?: number) => ptt.up(at), abort: () => ptt.abort(),
  });
  const pttButton = pttHold.attach;

  onDestroy(() => {
    stopWatchingTx();
    pttHold.destroy();
    ptt.destroy();
    rfPowerBinding.destroy();
    micGainBinding.destroy();
    driveGainBinding.destroy();
    compLevelBinding.destroy();
    monLevelBinding.destroy();
  });

  let owned = $derived(txState.intent === 'momentary');
  let starting = $derived(txState.phase === 'key-confirm-pending');
  let keyed = $derived(txState.phase === 'key-confirm-pending' || txState.phase === 'active');
  let latched = $derived(txState.fresh && txState.intent === 'latched');
  // MOR-6159: the key promises what the gesture really does — a double
  // tap latches unless the PTT style is momentary, so the latch-capable
  // style names the lock and the momentary style keeps the hold text.
  let pttTooltip: ControlTooltipName = $derived(
    latched ? 'unkey' : runtime.pttStyle === 'momentary' ? 'pttHold' : 'pttHoldLatch',
  );
  // MOR-6189: an owed release (`releasing`) no longer marks the key
  // disabled — the server admits the next key there, so the button never
  // claims otherwise; the UNKEYING… label below stays as the owed-release
  // lamp, exactly as before.
  let busy = $derived(txState.phase === 'releasing');
  // MOR-5433 round 2: the button follows the readback, not the command —
  // `TX` only once the readback says on, the keying wording while our key
  // is outstanding, the unconfirmed mark where the radio declares no TX
  // readback. The unkey control below stays ungated whatever the readback.
  let claim = $derived(txClaim(txState));
  let fault = $derived(txState.fault ?? txState.notice ?? null);
  // Only the managed projection may name RX/TX. Stale or uncertain stays unknown.
  let rf = $derived(
    txState.radioTx === 'on' || txState.txRisk === 'confirmed-on'
      ? 'on'
      : txState.fresh && txState.radioTx === 'off' && txState.txRisk === 'none'
        ? 'off'
        : 'unknown',
  );

  // Settings modal
  // The dialog must stay usable on short and bottom-anchored layouts (the
  // phone TX settings sheet): never collapse below its header plus a row.
  const MIN_TX_MODAL_HEIGHT = 160;
  let settingsOpen = $state(false);
  let modalStyle = $state('');
  let modalAnchor: HTMLElement | undefined = $state();

  $effect(() => {
    if (!settingsOpen) {
      consumeHiddenStatus(rfPowerBinding, rfPowerStatus);
      consumeHiddenStatus(micGainBinding, micGainStatus);
      consumeHiddenStatus(driveGainBinding, driveGainStatus);
      consumeHiddenStatus(compLevelBinding, compLevelStatus);
      consumeHiddenStatus(monLevelBinding, monLevelStatus);
      return;
    }
    if (!compActive) consumeHiddenStatus(compLevelBinding, compLevelStatus);
    if (!(showMon && monActive)) consumeHiddenStatus(monLevelBinding, monLevelStatus);
  });

  function openSettings(): void {
    if (modalAnchor) {
      const rect = modalAnchor.getBoundingClientRect();
      const w = 240;
      let left = rect.left;
      if (left + w > window.innerWidth - 8) left = window.innerWidth - 8 - w;
      if (left < 8) left = 8;
      // MOR-3845: fixed surfaces clear the shell chrome (`--rp-chrome-top`
      // on <html>). The dialog follows its anchor, but stays inside the
      // viewport: never above the chrome edge, never so low that less than
      // MIN_TX_MODAL_HEIGHT remains reachable, and height-capped at what is
      // left so the level rows and the settings link scroll into view
      // instead of running past the bottom edge.
      const chromeTop = Number.parseFloat(
        getComputedStyle(document.documentElement).getPropertyValue('--rp-chrome-top'),
      ) || 0;
      const top = Math.max(
        chromeTop + 8,
        Math.min(rect.bottom + 6, window.innerHeight - 8 - MIN_TX_MODAL_HEIGHT),
      );
      modalStyle =
        `top: ${top}px; left: ${left}px; width: ${w}px; ` +
        `max-height: calc(100dvh - ${top + 8}px); overflow-y: auto;`;
    }
    settingsOpen = true;
  }

  // Long-press to open settings
  const LONG_PRESS_MS = 500;
  let lpTimer: ReturnType<typeof setTimeout> | null = null;
  let lpSuppressClick = false;

  function lpStart(): void {
    lpSuppressClick = false;
    lpTimer = setTimeout(() => {
      lpTimer = null;
      lpSuppressClick = true;
      openSettings();
    }, LONG_PRESS_MS);
  }
  function lpEnd(): void {
    if (lpTimer) { clearTimeout(lpTimer); lpTimer = null; }
  }
</script>

{#if showTx}
  <div class="tx-panel" bind:this={modalAnchor}>
    <!-- TX indicator strip -->
    <div class="tx-strip" class:tx-active={rf === 'on'} data-testid="tx-strip" data-rf={rf}>
      {rf === 'on' ? '● TX' : ''}
    </div>

    <!-- Unkey is never gated: the latched gesture releases the TX lock. -->
    <button
      class="ptt-button"
      title={controlTooltip(pttTooltip)}
      {...{ [CAPABILITY_ATTRIBUTE]: latched ? undefined : TRANSMIT_CAPABILITIES.txHold.id }}
      {...{ [UNKEY_ATTRIBUTE]: latched ? '' : undefined }}
      class:ptt-held={owned && !latched}
      class:ptt-latched={latched}
      aria-disabled={starting}
      use:pttButton
    >
      {latched && claim === 'on-air' ? 'TX 🔒' : latched && claim === 'unconfirmed' ? 'TX… 🔒' : latched ? 'KEYING…' : starting ? 'MIC…' : keyed && claim === 'on-air' ? 'TX' : keyed ? (claim === 'unconfirmed' ? 'TX…' : 'MIC…') : busy ? 'UNKEYING…' : 'PTT'}
    </button>
    {#if fault}
      <!-- MOR-4978 round 4: same operator sentence as the TX panel
           (`faultMessage`) — never the bare wire code. -->
      <div class="tx-error" data-testid="tx-fault" data-fault={fault}>{faultMessage(txState)}</div>
    {/if}
    {#if showManagedTotControl}
      <ManagedTotControl />
    {/if}
    <!-- MOR-617: warn when TX was keyed with a non-LAN MOD input.
         MOR-1245: a host shell with its own fixed-position banner (mobile)
         suppresses this inline copy, keeping one banner on screen. -->
    {#if !suppressModInputTxWarning}
      <ModInputTxWarning />
    {/if}

    <div class="tx-button-grid">
      {#if finiteHandles}
        {@render finiteHandles.atu()}
        {@render finiteHandles.atuTune()}
        {@render finiteHandles.vox()}
        {@render finiteHandles.compressor()}
        {@render finiteHandles.monitor()}
      {:else}
      {#if showTuner}
        <HardwareButton
          active={atuActive}
          pressed={atuKnown ? atuActive : undefined}
          disabled={!atuKnown}
          indicator="edge-left"
          color={atuActive ? 'green' : 'gray'}
          onclick={onAtuToggle}
          title={controlTooltip('tuner')}
          data={{ [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.atu.id }}
        >
          ATU
        </HardwareButton>
        <HardwareButton
          active={atuTuning}
          pressed={atuKnown ? atuTuning : undefined}
          disabled={!atuKnown}
          indicator="edge-left"
          color={atuTuning ? 'red' : 'gray'}
          onclick={onAtuTune}
          title={controlTooltip('atuTune')}
          data={{ [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.tune.id }}
        >
          {atuTuning ? 'TUNING…' : 'TUNE'}
        </HardwareButton>
      {/if}

      {#if showVox}
        <HardwareButton
          active={voxActive}
          pressed={voxKnown ? voxActive : undefined}
          disabled={!voxKnown}
          indicator="edge-left"
          color="amber"
          onclick={onVoxToggle}
          title={controlTooltip('vox')}
          data={{ [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.vox.id }}
        >
          VOX
        </HardwareButton>
      {/if}
      {#if showComp}
        <HardwareButton
          active={compActive}
          pressed={compKnown ? compActive : undefined}
          disabled={!compKnown}
          indicator="edge-left"
          color="amber"
          onclick={onCompToggle}
          title={controlTooltip('compressor')}
          data={{ [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.txSettings.id }}
        >
          COMP{compActive && compLevel > 0 ? ` ${Math.round(compLevel / 2.55)}%` : ''}
        </HardwareButton>
      {/if}
      {#if showMon}
        <HardwareButton
          active={monActive}
          pressed={monKnown ? monActive : undefined}
          disabled={!monKnown}
          indicator="edge-left"
          color="amber"
          onclick={onMonToggle}
          title={controlTooltip('monitor')}
          data={{ [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.txSettings.id }}
        >
          MON{monActive && monLevel > 0 ? ` ${Math.round(monLevel / 2.55)}%` : ''}
        </HardwareButton>
      {/if}
      {/if}
      <HardwareButton
        indicator="edge-left"
        color="gray"
        title={controlTooltip('txLevels')}
        onclick={() => { if (!lpSuppressClick) openSettings(); lpSuppressClick = false; }}
        onpointerdown={lpStart}
        onpointerup={lpEnd}
        onpointercancel={lpEnd}
        onpointerleave={lpEnd}
      >
        ⚙ {t('core.settings.txLevels.trigger')}
      </HardwareButton>
    </div>
  </div>
{/if}

{#if settingsOpen}
  <button type="button" class="modal-backdrop" aria-label={t('core.settings.txLevels.close')} onclick={() => (settingsOpen = false)}></button>
  <div class="tx-modal" role="dialog" aria-label={t('core.settings.txLevels.dialogLabel')} style={modalStyle}>
    <div class="modal-header">
      <span class="modal-title">{t('core.settings.txLevels.title')}</span>
      <button class="modal-close" aria-label={t('common.action.close')} onclick={() => (settingsOpen = false)}>✕</button>
    </div>
    <div class="modal-body" {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txSettings.id }}>
      <div class="tx-level-slot" {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.rfPower.id }}>
        {#if scalarHandles}
          {@render scalarHandles.rfPower(levelPresentation(t('core.settings.txLevels.rfPower')))}
        {:else}
          <ValueControl {...feedbackIntegratedControl} label={t('core.settings.txLevels.rfPower')} binding={rfPowerBinding}
            title={controlTooltip('rfPower', rfPowerBinding.view.editable ? null : rfPowerAvailable ? t('core.settings.txLevels.disabledReason') : t('core.settings.txLevels.notAvailableNow'))}
            renderer="hbar" displayFn={rfPowerLabel} accentColor="var(--v2-accent-red)"
            issuedStatusPresentation={rfPowerStatus} variant="hardware-illuminated" />
          {#if !rfPowerBinding.view.editable}
            <p class="tx-level-reason">{t('core.settings.txLevels.disabledReason')}</p>
          {/if}
        {/if}
      </div>
      <!-- MOR-2658: each level value keeps its own reserved slot (`4ch`
           covers `100%`) so a first reading cannot shift the row. -->
      <div class="tx-level-slot">
        {#if scalarHandles}
          {@render scalarHandles.micGain(levelPresentation(t('core.settings.txLevels.micGain')))}
        {:else}
          <ValueControl {...feedbackIntegratedControl} label={t('core.settings.txLevels.micGain')} binding={micGainBinding}
            title={controlTooltip('micGain', micGainBinding.view.editable ? null : micGainAvailable ? t('core.settings.txLevels.disabledReason') : t('core.settings.txLevels.notAvailableNow'))}
            renderer="hbar" displayFn={rawTxLevelDisplay} accentColor="var(--v2-accent-orange)"
            issuedStatusPresentation={micGainStatus} variant="hardware-illuminated" />
          {#if !micGainBinding.view.editable}
            <p class="tx-level-reason">{t('core.settings.txLevels.disabledReason')}</p>
          {/if}
        {/if}
      </div>
      {#if compActive}
        <div class="tx-level-slot">
          {#if scalarHandles}
            {@render scalarHandles.compressorLevel(levelPresentation(t('core.settings.txLevels.compressorLevel')))}
          {:else}
            <ValueControl {...feedbackIntegratedControl} label={t('core.settings.txLevels.compressorLevel')} binding={compLevelBinding}
              title={controlTooltip('compressorLevel', compLevelBinding.view.editable ? null : compLevelAvailable ? t('core.settings.txLevels.disabledReason') : t('core.settings.txLevels.notAvailableNow'))}
              renderer="hbar" displayFn={rawTxLevelDisplay} accentColor="var(--v2-accent-orange)"
              issuedStatusPresentation={compLevelStatus} variant="hardware-illuminated" />
            {#if !compLevelBinding.view.editable}
              <p class="tx-level-reason">{t('core.settings.txLevels.disabledReason')}</p>
            {/if}
          {/if}
        </div>
      {/if}
      {#if showMon && monActive}
        <div class="tx-level-slot">
          {#if scalarHandles}
            {@render scalarHandles.monitorLevel(levelPresentation(t('core.settings.txLevels.monitorLevel')))}
          {:else}
            <ValueControl {...feedbackIntegratedControl} label={t('core.settings.txLevels.monitorLevel')} binding={monLevelBinding}
              title={controlTooltip('monitorLevel', monLevelBinding.view.editable ? null : monLevelAvailable ? t('core.settings.txLevels.disabledReason') : t('core.settings.txLevels.notAvailableNow'))}
              renderer="hbar" displayFn={rawTxLevelDisplay} accentColor="var(--v2-accent-orange)"
              issuedStatusPresentation={monLevelStatus} variant="hardware-illuminated" />
            {#if !monLevelBinding.view.editable}
              <p class="tx-level-reason">{t('core.settings.txLevels.disabledReason')}</p>
            {/if}
          {/if}
        </div>
      {/if}
      <div class="tx-level-slot">
        {#if scalarHandles}
          {@render scalarHandles.driveGain(levelPresentation(t('core.settings.txLevels.driveGain')))}
        {:else}
          <ValueControl {...feedbackIntegratedControl} label={t('core.settings.txLevels.driveGain')} binding={driveGainBinding}
            title={controlTooltip('driveGain', driveGainBinding.view.editable ? null : driveGainAvailable ? t('core.settings.txLevels.disabledReason') : t('core.settings.txLevels.notAvailableNow'))}
            renderer="hbar" displayFn={rawTxLevelDisplay} accentColor="var(--v2-accent-orange)"
            issuedStatusPresentation={driveGainStatus} variant="hardware-illuminated" />
          {#if !driveGainBinding.view.editable}
            <p class="tx-level-reason">{t('core.settings.txLevels.disabledReason')}</p>
          {/if}
        {/if}
        </div>
    </div>
    {#if openTxAudioSettings}
      <!-- Outside the capability-marked body on purpose: opening Settings is
           not a TX operation, and the link must stay usable whenever the
           dialog itself opens. -->
      <a href="#settings-tx-audio" class="tx-audio-settings-link" onclick={(event) => {
        event.preventDefault();
        settingsOpen = false;
        openTxAudioSettings();
      }}>{t('core.settings.txAudio.openLink')}</a>
    {/if}
  </div>
{/if}

<style>
  .tx-panel {
    padding: 8px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .tx-strip {
    text-align: center;
    font-family: 'Roboto Mono', monospace;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.1em;
    color: var(--v2-text-dim);
    padding: 3px 0;
    border-radius: 3px;
    border: 1px solid var(--v2-border);
    transition: all 0.15s;
  }

  .tx-strip.tx-active {
    color: var(--v2-accent-red, #ef4444);
    border-color: var(--v2-accent-red, #ef4444);
    background: rgba(239, 68, 68, 0.1);
    box-shadow: 0 0 8px rgba(239, 68, 68, 0.3);
  }

  .tx-button-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 6px;
  }

  .ptt-button {
    width: 100%;
    padding: 10px 0;
    border: 2px solid var(--v2-accent-red, #ef4444);
    border-radius: 6px;
    background: transparent;
    color: var(--v2-accent-red, #ef4444);
    font-family: 'Roboto Mono', monospace;
    font-size: 14px;
    font-weight: 700;
    letter-spacing: 0.1em;
    cursor: pointer;
    user-select: none;
    touch-action: none;
    transition: all 0.15s;
  }

  .ptt-button:hover {
    background: rgba(239, 68, 68, 0.08);
  }

  .ptt-button[aria-disabled="true"] {
    cursor: wait;
    opacity: 0.7;
  }

  .ptt-button.ptt-held,
  .ptt-button.ptt-latched {
    background: var(--v2-accent-red, #ef4444);
    color: #fff;
    box-shadow: 0 0 12px rgba(239, 68, 68, 0.4);
  }

  .tx-error {
    color: var(--v2-accent-red, #ef4444);
    font-size: 11px;
    line-height: 1.35;
  }

  .tx-button-grid > :global(button) {
    min-height: 34px;
    font-size: 12px;
  }

  .modal-backdrop {
    position: fixed;
    inset: 0;
    top: var(--rp-chrome-top, 0px); /* MOR-3845 */
    z-index: 10000;
    background: rgba(0, 0, 0, 0.3);
    border: 0;
    padding: 0;
    margin: 0;
  }

  .tx-modal {
    position: fixed;
    z-index: 10001;
    box-sizing: border-box;
    min-width: 220px;
    max-width: 280px;
    background: var(--v2-bg-darkest);
    border: 1px solid var(--v2-border-darker);
    border-radius: 6px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.5);
  }

  .modal-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 8px 10px;
    border-bottom: 1px solid var(--v2-border);
  }

  .modal-title {
    font-family: 'Roboto Mono', monospace;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.08em;
    color: var(--v2-text-subdued);
    text-transform: uppercase;
  }

  .modal-close {
    background: none;
    border: none;
    color: var(--v2-text-dim);
    cursor: pointer;
    font-size: 14px;
    padding: 0 2px;
  }

  .modal-close:hover {
    color: var(--v2-accent-red);
  }

  .modal-body {
    display: flex;
    flex-direction: column;
    gap: 10px;
    padding: 10px;
  }

  /* MOR-2658: the level value box stays reserved for unread AND each known
     value — `4ch` covers the widest text (`100%`), and `inline-block` is
     what makes the min-width apply to the renderer's inline value span, so
     a first reading cannot shift the row. */
  .tx-level-slot :global(.vc-value) {
    display: inline-block;
    min-width: 4ch;
    font-variant-numeric: tabular-nums;
  }

  .tx-level-reason {
    margin: 4px 0 0;
    color: var(--v2-text-dim, #888);
    font-size: 10px;
  }

  .tx-audio-settings-link {
    display: block;
    margin: 0 10px 10px;
    color: var(--v2-accent-cyan);
    font-size: 11px;
  }

</style>

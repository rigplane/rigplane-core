<!--
  Wiring for the semantic VFO + RX/TX reference vertical (MOR-1065).

  This is the ONLY place the two pure surfaces meet live state: it derives the
  MOR-1062 view model from the real runtime through
  `lib/runtime/adapters/radio-view-model-adapter`, hands the RX/TX surface a
  server-shaped TX snapshot from
  `lib/runtime/tx-controller/managed-app-host`, and
  turns the surfaces' callback intents into commands. The surfaces themselves
  stay presentation-only; the global TX lamp stays in
  AppGlobalHost (MOR-1059) and is not duplicated here.
  Both render the same server snapshot.
-->
<script module lang="ts">
  import type { HostedFaceComponentV1 } from '../../../component-kit-api/src/index';
  import type { ExternalPresentationRecord } from '../../skins/registry';

  export type {
    InstrumentComposition,
    InstrumentVfoAppearance,
    PanelChrome,
    StandardTxLayout,
  } from './instrument-composition';

  export interface ExternalPresentation {
    readonly record: ExternalPresentationRecord;
    readonly component: HostedFaceComponentV1;
    readonly isCurrent: () => boolean;
  }
</script>

<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { onDestroy, untrack, type Snippet } from 'svelte';
  import { getReceiveBandPlanSegments } from '$lib/stores/band-plan-region.svelte';
  import type {
    InstrumentComposition,
    InstrumentVfoAppearance,
    PanelChrome,
    StandardTxLayout,
  } from './instrument-composition';
  import { t } from '$lib/i18n';
  import { getFieldStatus, isFieldAvailable } from '$lib/state/field-status';
  import { getCommandLifecycle } from '$lib/stores/commands.svelte';
  import { getScopeSource, hasCapability } from '$lib/stores/capabilities.svelte';
  import { isLiveRadioAvailable } from '$lib/stores/connection.svelte';
  import { MemoryBookController } from '$lib/runtime/memory-list.svelte';
  import BandSelector from '../controls/BandSelector.svelte';
  import MemoryOpenButton from '../controls/MemoryOpenButton.svelte';
  import {
    closeMemoryWindow, isMemoryWindowOpen,
  } from '$lib/runtime/memory-window-state.svelte';
  import { presentationResources, runtime } from '$lib/runtime';
  import * as componentKitActivation from '../../component-kits/activation';
  import type { ScopeStream } from '$lib/runtime/scope-stream';
  import type { MoreScreenSnippet, ScopeRefOffset } from '../../components/spectrum/spectrum-toolbar-logic';
  import type { ScopeGeometry } from '$lib/runtime/scope-frame';
  import { EMPTY_SCOPE_PASSBAND_DISPLAY, projectScopePassbandDisplay } from '$lib/runtime/adapters/scope-passband-display';
  import type { ManagedScopeRegion } from '$lib/runtime/adapters/scope-display-projection';
  import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
  import {
    EMPTY_PBT_PRESENTATION, projectPbtPresentation, type PbtField,
    type PbtPresentationEvidence, type PbtPresentationState,
  } from '../../semantic/pbt-presentation-continuity';
  import { getManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
  import {
    bindSemanticSurfaceHandlers, getBreakInDelayControlFeedback, getDspControlFeedback,
    getAfLevelControlFeedback, projectDspControlFeedbackToDisplay,
    getFilterWidthControlFeedback, getRfPowerControlFeedback,
    getIfShiftControlFeedback, getPbtInnerHzControlFeedback, getPbtOuterHzControlFeedback,
    getCwPitchControlFeedback, getKeySpeedControlFeedback, getRfSqlControlFeedback,
    getTxAuxControlFeedback, type TxAuxControlFeedbackField,
    getPendingFrequencyHz, getTuningBurstFrequencyHz,
    getPendingFilterSelection, getPendingManualNotchWidth, getPendingNarrow, getPendingNbOn, getPendingNotchMode,
    getPendingNrOn, getPendingPreampLevel,
    getPendingRepeaterShift, getPendingRepeaterTone, getPendingToneFreq, getPendingRepeaterOffset,
    getRepeaterHandlers,
    getSystemHandlers, getDataModeArmed, getModInputArmed, getFilterShapeArmed,
    getModeArmed, getAgcArmed, getAttenuatorArmed,
    getFilterShapeControlFeedback,
    deriveMemoryPanelProps, getMemoryHandlers,
    getLocalTuneBlockedReason, getMemoryActionState, notifyOperator, requestRadioClear, requestRadioStore,
  } from '$lib/runtime/adapters/panel-adapters';
  import { publishMemoryNames } from '$lib/runtime/memory-names.svelte';
  import {
    hasVfoKeyPair, rfPowerScale, singleReadoutAbSelection, singleReadoutLetter, toRitXitProps, tuningSourceView,
    vfoSlotSelectable,
  } from '$lib/runtime/props/panel-props';
  import type { SemanticSurfaceName } from '../../presentation/layouts/contract';
  import {
    compositionSurfaces, useSurfacePlan, zoneShowsSurface,
  } from '../../presentation/workspace/resolution';
  import { controlDisplaySteps } from '$lib/radio/filter-controls';
  import AntennaSurface from '../../semantic/AntennaSurface.svelte';
  import AntennaInstrumentHost from '../../semantic/AntennaInstrumentHost.svelte';
  import BandSurface from '../../semantic/BandSurface.svelte';
  import BandInstrumentHost from '../../semantic/BandInstrumentHost.svelte';
  import FrequencyEntryDialog from '../../semantic/FrequencyEntryDialog.svelte';
  import { isFrequencyTunable, type BandControlLayout } from '../../semantic/band-instruments';
  import DspSurface, {
    type DspLevelField, type DspSurfacePart, type DspToggleField,
  } from '../../semantic/DspSurface.svelte';
  import DspInstrumentHost from '../../semantic/DspInstrumentHost.svelte';
  import type {
    DspFiniteHandles, DspFiniteLayout, DspSettingsPanel,
  } from '../../semantic/dsp-instruments';
  import DspScalarHost from '../../semantic/DspScalarHost.svelte';
  import type { DspScalarLayout } from '../../semantic/dsp-scalars';
  import FilterSurface from '../../semantic/FilterSurface.svelte';
  import ModeSurface from '../../semantic/ModeSurface.svelte';
  import FilterInstrumentHost from '../../semantic/FilterInstrumentHost.svelte';
  import type { FilterFiniteLayout } from '../../semantic/filter-instruments';
  import MetersSurface from '../../semantic/MetersSurface.svelte';
  import StationMeterInstrumentHost, {
    type StationMeterAuthorityPublication,
    type StationMeterInstrumentHandles,
    type SubscribeStationMeterAuthority,
  } from '../../semantic/StationMeterInstrumentHost.svelte';
  import type { MeterContinuitySession } from '../../primitives/meters/meter-ballistics.svelte';
  import type { ControlAuthorityPublication } from '$lib/runtime/frontend-runtime';
  import {
    createFiniteRendererContext,
    type FiniteRendererContext,
  } from '../../primitives/control-instruments/control-instrument-renderer.svelte';
  import type { ReceiverId, RadioViewModel, VfoSlot } from '../../semantic/radio-view-model';
  import {
    shiftFromDirection, stepOffsetHz, stepToneFreq, type RepeaterPending, type RepeaterShift,
  } from '$lib/radio/repeater-transitions';
  import RfFrontEndSurface, {
    type RfFrontEndLevelField,
  } from '../../semantic/RfFrontEndSurface.svelte';
  import RfFrontEndInstrumentHost from '../../semantic/RfFrontEndInstrumentHost.svelte';
  import type { RfFrontEndFiniteLayout } from '../../semantic/rf-front-end-instruments';
  import RitXitScanSurface, {
    type RitXitScanSurfacePart,
  } from '../../semantic/RitXitScanSurface.svelte';
  import RitXitScanInstrumentHost from '../../semantic/RitXitScanInstrumentHost.svelte';
  import RxAudioSurface from '../../semantic/RxAudioSurface.svelte';
  import RxAudioInstrumentHost from '../../semantic/RxAudioInstrumentHost.svelte';
  import type { RxAudioFiniteLayout } from '../../semantic/rx-audio-instruments';
  import RxTxSurface from '../../semantic/RxTxSurface.svelte';
  import ScopeDisplaySurface from '../../semantic/ScopeDisplaySurface.svelte';
  import ReceiverInstrumentHost, {
    type ReceiverVfoAppearance,
  } from '../../semantic/ReceiverInstrumentHost.svelte';
  import TxAuxScalarHost from '../../semantic/TxAuxScalarHost.svelte';
  import HostedFaceInstrumentBridge from '../../component-kits/HostedFaceInstrumentBridge.svelte';
  import TxAuxFiniteHost from '../../semantic/TxAuxFiniteHost.svelte';
  import TxAuxSurface, {
    TX_AUX_FEEDBACK_LEVELS, type TxAuxFeedbackLevelField, type TxAuxLevelFeedback,
    type TxAuxLevelField, type TxAuxToggleField,
  } from '../../semantic/TxAuxSurface.svelte';
  import type { TxAuxScalarHandles } from '../../semantic/tx-aux-scalar';
  import type { TxAuxFiniteHandles } from '../../semantic/tx-aux-finite';
  import VfoOperationSeatHost, {
    type VfoOperationHandles,
  } from '../../semantic/VfoOperationSeatHost.svelte';
  import {
    vfoMemoryField,
    type VfoOperationCallbacks, type VfoOperationProjectionInput,
  } from '../../semantic/vfo-operation-projection';
  import { faultMessage, isCompletedCutFault, isNotTransmittingNotice, isUnknownTxStateNotice, keyBlockedReasons } from '../../semantic/rx-tx-surface';
  import VfoSurface, { type VfoSelection } from '../../semantic/VfoSurface.svelte';
  import VfoSelectKeys from '../../semantic/VfoSelectKeys.svelte';
  import { createVfoSelectionWait, selectedVfoLetter } from '../../semantic/vfo-selection.svelte';
  import SemanticControlPanel from '../layout/SemanticControlPanel.svelte';
  import ModInputTxWarning from '../panels/ModInputTxWarning.svelte';
  import CwKeyerSurface, { type CwLevelField } from '../../semantic/CwKeyerSurface.svelte';
  import CwKeyerInstrumentHost, {
    type CwKeyerInstrumentHandles,
  } from '../../semantic/CwKeyerInstrumentHost.svelte';
  import MemoryWindow, { type MemoryWindowRadio } from '../../semantic/MemoryWindow.svelte';
  import RepeaterSurface, { repeaterReceiver } from '../../semantic/RepeaterSurface.svelte';
  import ScopeControlsSurface, {
    type ScopeChoiceField, type ScopeToggleField,
  } from '../../semantic/ScopeControlsSurface.svelte';
  import {
    forReceiver, forSlot, receiversOf, slotsOf,
    isActiveStrip, isActiveSlotStrip, isOperationalStrip,
    type StripSlot,
  } from './dual-receiver-strips';
  import { guardRadioViewModel } from './radio-view-model-guard';
  import {
    type LcdSpectrumSource,
  } from '../../skins/segmentline/lcd-display-contract';

  /**
   * `'single'` (default) is the pre-MOR-1067 composition, wrapped per zone
   * when `regions` says so. `'dual'` is the dual-receiver-cockpit's per-
   * receiver channel strips (MOR-1067): still ONE shared RxTxSurface and
   * ONE TX lease below — ONLY the VFO half splits, so there is still exactly
   * one authoritative key/unkey action surface regardless of `strips`.
   *
   * MOR-1068: in `'dual'` the composed blocks carry `data-zone-id` values
   * drawn from the `dual-receiver-cockpit` layout manifest's declared zones
   * (`presentation/layouts/dual-receiver-cockpit.ts`). A test reads the ids out
   * of the real registry and requires exactly these in the rendered tree
   * (MOR-1067 verification F6).
   */
  interface Props {
    children?: Snippet<[InstrumentComposition]>;
    externalPresentation?: ExternalPresentation | null;
    strips?: 'single' | 'dual';
    /**
     * What ONE strip of the `dual` composition is. `'receiver'` (default) is
     * the shipped deck: one strip per structural receiver. `'slot'` is owner
     * ruling R58's deck: one strip per DECK SLOT, so a single-receiver radio
     * gets its unselected VFO in the second column. Read only under
     * `strips === 'dual'`.
     */
    stripBy?: 'receiver' | 'slot';
    regions?: boolean;
    regionContent?: Snippet<[Snippet | undefined, ManagedScopeRegion | undefined]>;
    scopeControlsInRegionContent?: boolean;
    regionExtras?: Snippet<['left' | 'right']>;
    vfoAppearance?: 'semantic' | 'sdr' | 'standard';
    /**
     * MOR-2662 (owner ruling 2026-09-26): forwarded to the single
     * composition's `VfoSurface` — `'active'` is the phone's one-tile
     * presentation (only the active VFO's tile). Default `'all'` keeps every
     * other mount byte-identical; the dual strips composition never reads it.
     */
    vfoTiles?: 'all' | 'active';
    /** MOR-1245 — set by a shell that mounts its OWN fixed-position
     *  `ModInputTxWarning` (MobileRadioLayout, both orientations), so the
     *  `txAdjacentAlerts` instance suppresses itself and the preflight
     *  cannot render twice. Default keeps every other composition. */
    suppressModInputTxWarning?: boolean;
    /** Whether the fallback band key PRINTS its permit sentence. The key's
     *  accessible name and its `data-default-permit` carry that fact either
     *  way — `semantic/BandInstrumentHost.svelte` owns the fact, the face
     *  owns the print. */
    bandPermitCaption?: boolean;
    displayFrameSource?: LcdSpectrumSource;
    readonlyDisplay?: Snippet<[RadioViewModel, ScopeStream | null, ScopeStream | null]>;
    displayAudioScope?: boolean;
    /**
     * MOR-2442 — opt-in for a BARE consumer (mobile's self-contained default
     * composition, where neither `children` nor `regions`/`regionContent` is
     * in use): compute the managed scope region and expose it through the
     * bindable `managedScopeRegion` below, so the consumer forwards it to its
     * own scope panel instead of subscribing a second time.
     */
    scopeManaged?: boolean;
    /** MOR-2442 — the managed region output for the bare `scopeManaged` consumer. */
    managedScopeRegion?: ManagedScopeRegion | undefined;
    /**
     * MOR-6666 — LCD transmit bar. When true, the single/default composition
     * below does NOT render the `rxTx` surface inline; the shell renders it
     * instead through the `deferredRxTx` snippet below. Only the bare mount
     * (`LcdLayout`) passes it — the `regions` and `dual` compositions never
     * do, so their placement is untouched.
     */
    deferRxTx?: boolean;
    /**
     * MOR-6666 — the deferred `rxTx` body for the `deferRxTx` shell above.
     * The snippet stays defined here, beside the single `<RxTxSurface>` tag
     * it renders, so single TX authority remains a property of the source.
     */
    deferredRxTx?: Snippet | undefined;
  }
  /**
   * MOR-2231 — `regions` routes `vfo`/`rxTx` through the generic `zoned()`
   * path in the SINGLE composition, so each gains the zone element its
   * layout's plan names. `false` renders both exactly as before: no wrapper,
   * no `data-zone-id`.
   *
   * `RadioLayout.svelte` is the only site that passes it. Five take the
   * default, and `regions` is read on three of them — `LcdLayout`,
   * `MobileRadioLayout` and `frontend/fixtures/ReferenceLayout.svelte` —
   * because it is read only in the `{:else}` single branch.
   * `DualReceiverCockpit` and `PeerSplitLayout` mount `strips="dual"`, where
   * it is never evaluated. (Enumerated with `git grep -n
   * "<SemanticRadioSurfaces" -- .`, unscoped: a path-scoped search cannot see
   * `frontend/fixtures/`, which is how an earlier revision of this comment
   * came to name four.)
   *
   * A PROP rather than a plan lookup because the plan cannot answer the
   * question: `desktop-v2` and `sdr-test` declare the same two zone ids, so
   * `zoneOwning()` returns non-null on both faces.
   */
  let {
    children: hostedChildren, externalPresentation = null, strips = 'single', stripBy = 'receiver', regions = false, regionContent, scopeControlsInRegionContent = false, regionExtras, vfoAppearance = 'semantic', vfoTiles = 'all', suppressModInputTxWarning = false, bandPermitCaption = true, displayFrameSource, readonlyDisplay, displayAudioScope = false, scopeManaged = false, managedScopeRegion = $bindable(), deferRxTx = false, deferredRxTx = $bindable<Snippet | undefined>(undefined),
  }: Props = $props();

  /**
   * MOR-1082 — the workspace's per-zone `visibleSurfaces`/`zoneOrder`, resolved
   * by the composition root (App) against the ACTIVE layout manifest and read
   * here through a context getter. The manifest itself is deliberately still
   * NOT imported (see `strips` below): App owns the lookup, this file owns only
   * the consultation.
   *
   * It can ONLY subtract. `zoneShows` answers "unchanged" whenever there is no
   * plan (a standalone mount) or the active layout declares no such zone, the
   * plan can never contain a surface the manifest did not declare, and the
   * self-gates below (`view`, `view?.txAux`, `view?.meters`) are untouched — so
   * "the workspace says visible" can never mount a surface whose view-model
   * group is absent. `singleOrder` likewise falls back to the composed order,
   * so the vertical can never resolve to a screen with no RX/TX surface.
   */
  const surfacePlan = useSurfacePlan();
  const SINGLE_COMPOSITION: readonly SemanticSurfaceName[] = ['vfo', 'rxTx'];
  let singleOrder = $derived(compositionSurfaces(surfacePlan(), SINGLE_COMPOSITION));
  function zoneShows(zoneId: string, surface: SemanticSurfaceName): boolean {
    return zoneShowsSurface(surfacePlan(), zoneId, surface);
  }
  /**
   * MOR-2231 (step 1, batch 5) — whether the single composition's OPTIONAL
   * surfaces may still render outside a zone. See their render sites below.
   *
   * `regions` means the caller lays the zone boxes out as grid items, so a
   * surface reaching that path with no zone would be an unplaced item. The
   * reachable way for `zoneOwning()` to answer null there is a workspace
   * SUBTRACTION that emptied the zone (an imported or persisted document;
   * `resolveSurfacePlan` force-restores anything in `requiredSemanticSurfaces`).
   *
   * A mount with NO plan at all is excluded deliberately: no zone element
   * exists then for ANY surface, so there is no arrangement to be unplaced
   * beside — withholding the body would cost a readout and prevent nothing.
   */
  let allowBareSurfaces = $derived((!regions && hostedChildren === undefined) || surfacePlan() === null);
  /**
   * MOR-1336 (v3-rework S4) — the DECLARED zone that mounts `surface`, or
   * `null` when no zone does.
   *
   * This is the whole zone-ownership mechanism, and it is GENERIC: any
   * `SEMANTIC_SURFACE_NAMES` member a layout declares mounts through the one
   * `zoned` path below, so the next declarable surface needs no new code and
   * `txAux` is not a third hardcoded special case beside `vfo`/`rxTx`.
   *
   * It reads the SURFACE PLAN, never a manifest — this file stays manifest-blind
   * (the MOR-1068 cycle). That works because `resolveSurfacePlan` keys its map
   * by `manifest.zones`, so the plan's KEY SET is exactly the active layout's
   * declared-zone set. App already computes it; this only consults it.
   *
   * A `null` result renders bare only when the caller permits that fallback.
   * The ordered SDR caller below rejects it for a resolved plan, so workspace
   * subtraction removes both zone and body; a no-plan mount keeps the body.
   */
  function zoneOwning(surface: SemanticSurfaceName): string | null {
    const plan = surfacePlan();
    if (plan === null) return null;
    for (const [zoneId, surfaces] of plan) if (surfaces.includes(surface)) return zoneId;
    return null;
  }
  /** The dual composition's per-receiver strips, after the workspace. Filtering
   *  the `{#each}` SOURCE rather than wrapping its body keeps ONE place that
   *  decides a strip's zone id — the id the DOM carries is the id consulted. */
  function visibleStrips(model: RadioViewModel) {
    return receiversOf(model)
      .map((receiverId, index) => ({
        receiverId, zoneId: index === 0 ? 'primary-vfo' : 'secondary-vfo',
      }))
      .filter(({ zoneId }) => zoneShows(zoneId, 'vfo'));
  }
  interface RenderedStrip {
    key: string;
    receiverId: ReceiverId;
    zoneId: string;
    /** Omitted on the `receiver` path, so its `.channel-strip` carries no
     *  `data-strip-slot` attribute at all. */
    slotPosition?: 'primary' | 'secondary';
    sliced: RadioViewModel;
    /** Whether this column carries the deck's active mark. Per RECEIVER on the
     *  `receiver` path; per SLOT on the `slot` path, where two columns can
     *  share one receiver (`isActiveSlotStrip`). */
    active: boolean;
    /** This column's accessible group name. */
    groupLabel: string;
  }
  /**
   * A slot column's accessible name. The column carrying the receiver's
   * instruments takes the receiver name the shipped decks use; a column
   * carrying none is named by its own VFO position, so the two columns of a
   * one-receiver deck are not one name twice (MOR-2425).
   */
  function slotGroupLabel(slot: StripSlot, sliced: RadioViewModel): string {
    const positionLabel = sliced.vfos[0]?.label;
    return slot.ownsReceiverInstruments || positionLabel === undefined
      ? t('core.vfo.receiverGroupLabel', { receiver: slot.receiver })
      : positionLabel;
  }
  /**
   * MOR-2425 / R58: the same two zones, sliced by DECK SLOT instead of by
   * receiver. On a two-receiver radio the two agree entry for entry; on a
   * one-receiver radio the slot path gives the unselected VFO the second
   * column, with no receiver instruments of its own (`forSlot`).
   */
  function renderedStrips(model: RadioViewModel): RenderedStrip[] {
    if (stripBy === 'slot') {
      return slotsOf(model)
        .map((slot, index): RenderedStrip => {
          const sliced = forSlot(model, slot);
          return {
            key: slot.key,
            receiverId: slot.receiver,
            zoneId: index === 0 ? 'primary-vfo' : 'secondary-vfo',
            slotPosition: index === 0 ? 'primary' : 'secondary',
            sliced,
            active: isActiveSlotStrip(model, slot),
            groupLabel: slotGroupLabel(slot, sliced),
          };
        })
        .filter(({ zoneId }) => zoneShows(zoneId, 'vfo'));
    }
    return visibleStrips(model).map(({ receiverId, zoneId }): RenderedStrip => ({
      key: receiverId,
      receiverId,
      zoneId,
      sliced: forReceiver(model, receiverId),
      active: isActiveStrip(model, receiverId),
      groupLabel: t('core.vfo.receiverGroupLabel', { receiver: receiverId }),
    }));
  }

  const semanticHandlers = bindSemanticSurfaceHandlers();
  const vfo = semanticHandlers.vfo;

  let directFrequencyEntrySupported = $derived(
    runtime.caps?.capabilities.includes('vfo_freq_direct') === true
      && runtime.caps.receivers === 1
      && runtime.caps.vfoScheme === 'ab',
  );
  let receiverFrequencyEntrySupported = $derived(
    runtime.caps?.vfoScheme === 'main_sub' || runtime.caps?.vfoScheme === 'single',
  );
  let frequencyEntrySupported = $derived(
    directFrequencyEntrySupported || receiverFrequencyEntrySupported,
  );

  type FrequencyEntryCapture = Readonly<{
    target: VfoSelection;
    expectedActiveSlot?: 'A' | 'B' | 'selected';
    reportedSlot: 'A' | 'B' | null;
    providerGeneration: number;
    sessionEpoch: number;
    topologyId: string;
    trigger: HTMLElement;
    typedDigit?: string;
  }>;
  let frequencyEntryCapture = $state<FrequencyEntryCapture | null>(null);
  let frequencyEntryLifecycle = $state<{ id: string; epoch: number } | null>(null);
  /** Why the last press of Enter or Set sent nothing. */
  let frequencyEntrySendRefusal = $state<string | null>(null);

  const FREQUENCY_AUTHORITY_CHANGED = 'Radio authority changed. Close this dialog and open it again.';

  /** The A/B letter the radio reports as in use on `receiver`, or null when it
   *  reports none. A held reading counts: only a change of it matters here. */
  function reportedSlot(receiver: 'MAIN' | 'SUB'): 'A' | 'B' | null {
    const key = receiver === 'SUB' ? 'sub' : 'main';
    const letter = runtime.state?.[key]?.activeSlot;
    return (letter === 'A' || letter === 'B')
      && getFieldStatus(runtime.state, `${key}.activeSlot`)?.observed === true ? letter : null;
  }

  function frequencyAuthorityMatches(capture: FrequencyEntryCapture): boolean {
    const state = runtime.state, caps = runtime.caps, session = runtime.controlSession;
    const model = toRadioViewModel(state, caps);
    const baseMatches = session.state === 'connected' && session.epoch === capture.sessionEpoch
      && state?.providerGeneration === capture.providerGeneration
      && caps?.providerGeneration === capture.providerGeneration
      && model?.topologyId === capture.topologyId
      && model.vfos.some((candidate) => candidate.receiver === capture.target.receiver
        && slotIdentity(candidate.slot) === slotIdentity(capture.target.slot));
    if (!baseMatches || caps == null || state == null) return false;
    // "Selected", or a receiver's one readout, is whichever VFO is in use: once
    // that changes, the same words name another VFO.
    if (capture.target.slot.kind !== 'slotted'
      && reportedSlot(capture.target.receiver) !== capture.reportedSlot) return false;
    if (capture.target.slot.kind === 'unslotted') {
      return caps.vfoScheme === 'main_sub' || caps.vfoScheme === 'single';
    }
    if (capture.target.slot.kind === 'relative') {
      return directFrequencyEntrySupported && caps.vfoReadback === 'selected_unselected'
        && capture.target.receiver === 'MAIN';
    }
    if (capture.target.slot.kind !== 'slotted' || capture.target.receiver !== 'MAIN') return false;
    const activeSlot = state.main?.activeSlot;
    const slotStatus = getFieldStatus(state, 'main.activeSlot');
    return caps.capabilities.includes('vfo_freq_direct')
      && caps.receivers === 1 && caps.vfoScheme === 'ab'
      && slotStatus?.observed === true && slotStatus.freshness === 'fresh'
      && slotStatus.availability === 'available'
      && activeSlot === capture.expectedActiveSlot;
  }

  /** MOR-7237: why the dialog cannot open; the operator always hears it. */
  type FrequencyEntryRefusal =
    | 'core.toast.commandNotSentReconnecting'
    | 'core.disabledReason.missing'
    | 'core.band.entry.reason.receiverUnconfirmed'
    | 'core.vfo.ops.identityUnknownReason'
    | 'core.vfo.select.receiverUnavailableReason'
    | 'core.memory.window.saveDisabledUnknown';
  function refuseFrequencyEntry(reason: FrequencyEntryRefusal): void {
    // An empty code: the notice shows this already localized text as it is.
    notifyOperator('warning', t(reason), '');
  }

  /** Why `vfo.onFreqChange` would drop a frequency for this receiver without a
   *  word, or null when it would send it. Mode, which the shared check also
   *  covers, does not matter to a frequency. */
  function receiverFrequencyRefusal(receiver: 'MAIN' | 'SUB'): FrequencyEntryRefusal | null {
    const blocked = getLocalTuneBlockedReason(receiver);
    if (blocked === null) return null;
    if (blocked === 'core.memory.window.receiverUnknown') return 'core.vfo.select.receiverUnavailableReason';
    const key = receiver === 'SUB' ? 'sub' : 'main';
    return typeof runtime.state?.[key]?.freqHz === 'number' && isFieldAvailable(runtime.state, `${key}.freqHz`)
      ? null : 'core.memory.window.saveDisabledUnknown';
  }

  function openFrequencyEntry(target: VfoSelection, trigger: HTMLElement, typedDigit?: string): void {
    const state = runtime.state, caps = runtime.caps, session = runtime.controlSession;
    const stateGeneration = state?.providerGeneration;
    const model = toRadioViewModel(state, caps);
    if (state == null || caps == null || session.state !== 'connected'
      || !Number.isSafeInteger(stateGeneration)
      || stateGeneration !== caps.providerGeneration
      || model === null) return refuseFrequencyEntry('core.toast.commandNotSentReconnecting');
    // Without the band group the dialog has no field to type into.
    if (!frequencyEntrySupported || model.band === undefined) {
      return refuseFrequencyEntry('core.disabledReason.missing');
    }
    // The entry field stays disabled while the active receiver is unknown.
    if (model.activeReceiver.status !== 'known') {
      return refuseFrequencyEntry('core.band.entry.reason.receiverUnconfirmed');
    }
    const candidateExists = model.vfos.some((candidate) => candidate.receiver === target.receiver
      && slotIdentity(candidate.slot) === slotIdentity(target.slot));
    if (!candidateExists || target.slot.kind === 'unknown') {
      return refuseFrequencyEntry('core.vfo.ops.identityUnknownReason');
    }
    // A frequency sent to an unavailable receiver would be dropped in silence.
    if (!isOperationalStrip(model, target.receiver)) {
      return refuseFrequencyEntry('core.vfo.select.receiverUnavailableReason');
    }
    let expectedActiveSlot: FrequencyEntryCapture['expectedActiveSlot'];
    if (target.slot.kind === 'relative') {
      if (target.receiver !== 'MAIN' || !directFrequencyEntrySupported
        || caps.vfoReadback !== 'selected_unselected') {
        return refuseFrequencyEntry('core.disabledReason.missing');
      }
      expectedActiveSlot = 'selected';
    } else if (target.slot.kind === 'slotted') {
      if (target.receiver !== 'MAIN' || !directFrequencyEntrySupported) {
        return refuseFrequencyEntry('core.disabledReason.missing');
      }
      const activeSlot = state.main?.activeSlot;
      const slotStatus = getFieldStatus(state, 'main.activeSlot');
      if (slotStatus?.observed !== true || slotStatus.freshness !== 'fresh'
        || slotStatus.availability !== 'available'
        || (activeSlot !== 'A' && activeSlot !== 'B')) {
        return refuseFrequencyEntry('core.vfo.ops.identityUnknownReason');
      }
      expectedActiveSlot = activeSlot;
    } else if (caps.vfoScheme !== 'main_sub' && caps.vfoScheme !== 'single') {
      return refuseFrequencyEntry('core.disabledReason.missing');
    } else {
      const refusal = receiverFrequencyRefusal(target.receiver);
      if (refusal !== null) return refuseFrequencyEntry(refusal);
    }
    frequencyEntryLifecycle = null;
    frequencyEntrySendRefusal = null;
    const capture = Object.freeze<FrequencyEntryCapture>({
      target: Object.freeze({ receiver: target.receiver, slot: Object.freeze({ ...target.slot }) }),
      expectedActiveSlot, reportedSlot: reportedSlot(target.receiver),
      providerGeneration: stateGeneration as number, sessionEpoch: session.epoch,
      topologyId: model.topologyId, trigger, typedDigit,
    });
    frequencyEntryCapture = capture;
  }

  /** Why this entry cannot be sent right now, or null while it can. */
  function frequencyEntryRefusal(capture: FrequencyEntryCapture): string | null {
    if (!frequencyAuthorityMatches(capture)) return FREQUENCY_AUTHORITY_CHANGED;
    const refusal = capture.target.slot.kind === 'unslotted'
      ? receiverFrequencyRefusal(capture.target.receiver) : null;
    return refusal === null ? null : t(refusal);
  }
  let frequencyEntryBlock = $derived(frequencyEntryCapture === null ? null
    : frequencyEntryRefusal(frequencyEntryCapture));
  let frequencyEntryCommand = $derived(frequencyEntryLifecycle === null ? undefined
    : getCommandLifecycle(frequencyEntryLifecycle.id, frequencyEntryLifecycle.epoch));
  let frequencyEntryStatus = $derived.by(() => {
    if (frequencyEntryBlock !== null) return frequencyEntryBlock;
    if (frequencyEntrySendRefusal !== null) return frequencyEntrySendRefusal;
    const command = frequencyEntryCommand;
    if (command?.status === 'pending') return 'Sending frequency…';
    if (command?.status === 'acknowledged') {
      const slot = frequencyEntryCapture?.target.slot;
      return slot?.kind === 'relative' && slot.role === 'unselected'
        ? 'Waiting for the unselected VFO readback…' : 'Waiting for the selected VFO readback…';
    }
    if (command?.status === 'confirmed') return 'Frequency confirmed.';
    if (command?.status === 'failed' || command?.status === 'timed-out'
      || command?.status === 'cancelled') return command.error ?? 'Frequency change was not confirmed.';
    return undefined;
  });
  let frequencyEntrySubmitEnabled = $derived(frequencyEntryBlock === null
    && frequencyEntryCommand?.status !== 'pending'
    && frequencyEntryCommand?.status !== 'acknowledged'
    && frequencyEntryCommand?.status !== 'confirmed');
  $effect(() => {
    if (frequencyEntryCommand?.status !== 'confirmed') return;
    frequencyEntryCapture = null;
    frequencyEntryLifecycle = null;
  });
  const systemIntents = getSystemHandlers();
  /** MOR-1307: the shipped band vocabulary, composed rather than forked. */
  const band = semanticHandlers.band;
  /**
   * MOR-1265. The two v2 handler factories already carry every txAux intent
   * (`makeVoxHandlers` owns gain/anti-VOX/delay, `makeTxHandlers` the rest);
   * composing them keeps ONE command vocabulary rather than a v3 fork of it.
   * The two maps below exist so the pure surface can stay field-addressed —
   * agreement with the shipped canonical handler names is pinned against the
   * real command module.
   */
  const txAuxIntents = { ...semanticHandlers.vox, ...semanticHandlers.tx };
  const TX_AUX_TOGGLE_INTENT: Record<TxAuxToggleField, () => void> = {
    atu: txAuxIntents.onAtuToggle, vox: txAuxIntents.onVoxToggle,
    compressor: txAuxIntents.onCompToggle, monitor: txAuxIntents.onMonToggle,
  };
  const TX_AUX_LEVEL_INTENT: Record<TxAuxLevelField, (value: number) => void> = {
    rfPower: txAuxIntents.onRfPowerChange, micGain: txAuxIntents.onMicGainChange,
    driveGain: txAuxIntents.onDriveGainChange, voxGain: txAuxIntents.onVoxGainChange,
    antiVoxGain: txAuxIntents.onAntiVoxGainChange, voxDelay: txAuxIntents.onVoxDelayChange,
    compressorLevel: txAuxIntents.onCompLevelChange, monitorLevel: txAuxIntents.onMonLevelChange,
  };
  const TX_AUX_FEEDBACK_FIELD: Readonly<Record<
    TxAuxFeedbackLevelField, TxAuxControlFeedbackField
  >> = {
    micGain: 'micGain', driveGain: 'driveGain', voxGain: 'voxGain',
    antiVoxGain: 'antiVoxGain', voxDelay: 'voxDelay',
    compressorLevel: 'compressorLevel', monitorLevel: 'monitorGain',
  };
  /**
   * MOR-1279. The RX-audio intent vocabulary, composed from the SHIPPED
   * canonical handlers rather than forked: monitor mode + AF level from
   * `makeRxAudioHandlers` (whose `onAfLevelChange` takes 0..1 — the contract's
   * own unit, so nothing rescales on the way out either), routing from
   * `makeAudioRoutingHandlers`, and the MOD-input remedy from
   * `makeModeHandlers().onSetModInputLan` — the SAME command
   * `ModInputTxWarning`'s "Set LAN" fires, so a mismatch has one fix, not two.
   * `ModInputTxWarning` itself is untouched and stays in the rx-tx zone.
   */
  const rxAudioIntents = semanticHandlers.rxAudio;
  const routingIntents = semanticHandlers.audioRouting;
  /**
   * MOR-1309. The antenna intent vocabulary, composed from the SHIPPED command
   * bus rather than forked — `set_antenna_1`/`set_antenna_2`/the two RX-ANT
   * commands are exactly what `AntennaPanel` fires today. The port map exists
   * so the pure surface can stay PORT-addressed while the bus stays
   * command-addressed; a port the bus cannot name is unreachable by
   * construction rather than by a silent no-op.
   */
  const antennaIntents = semanticHandlers.antenna;
  const ANTENNA_PORT_INTENT: Record<number, () => void> = {
    1: antennaIntents.onSelectAnt1, 2: antennaIntents.onSelectAnt2,
  };
  const setModInputLan = () => semanticHandlers.mode.onSetModInputLan();
  /**
   * MOR-1304. `makeModeHandlers` owns mode/dataMode intents, `makeFilterHandlers`
   * the rest — the SAME v2 command vocabulary `FilterPanel` already dispatches
   * through, composed once here rather than forked for the semantic surface.
   * Unlike `txAuxIntents` above, `FilterSurface`'s props already match these
   * names 1:1, so no per-field `Record` indirection is needed.
   */
  const filterIntents = { ...semanticHandlers.mode, ...semanticHandlers.filter };
  /**
   * MOR-1305. `makeDspHandlers`/`makeAgcHandlers` already carry every dsp
   * intent; the two maps below keep the pure surface field-addressed, same
   * precedent as `TX_AUX_*_INTENT` above — agreement with the shipped
   * canonical handler names is exercised against the real module in the component
   * test, not re-asserted here.
   */
  const dspIntents = semanticHandlers.dsp;
  let standardDspSettings = $state<DspSettingsPanel | null>(null);
  const DSP_TOGGLE_INTENT: Record<DspToggleField, (next: boolean) => void> = {
    nrActive: (next) => dspIntents.onNrModeChange(next ? 1 : 0),
    nbActive: (next) => dspIntents.onNbToggle(next),
  };
  const DSP_LEVEL_INTENT: Record<DspLevelField, (value: number) => void> = {
    nrLevel: dspIntents.onNrLevelChange, nbLevel: dspIntents.onNbLevelChange,
    nbDepth: dspIntents.onNbDepthChange, nbWidth: dspIntents.onNbWidthChange,
    notchFreq: dspIntents.onNotchFreqChange, manualNotchWidth: dspIntents.onManualNotchWidthChange,
    agcTimeConstant: dspIntents.onAgcTimeChange,
  };
  const agcIntents = semanticHandlers.agc;
  /**
   * `agcLabels`/`nbLevelMax`/`nbLevelPercent` are pure caps-echo display
   * metadata, NOT `dsp` facts (MOR-1290/MOR-1305 carry-forward 1) — read
   * straight off `runtime.caps` here, at the one seam that already holds it
   * for the `toRadioViewModel` call below, verbatim `toDspProps`'s own
   * fallbacks (`lib/runtime/props/panel-props.ts`).
   *
   * MOR-1547: no fabricated IC-7610-shaped FAST/MID/SLOW dict when the
   * profile declares no agcLabels — `{}` lets `buildAgcOptions`
   * (agc-utils.ts) fall back to the honest raw mode number per-entry.
   */
  let agcLabels = $derived(runtime.caps?.agcLabels ?? {});
  let nbLevelRange = $derived(runtime.caps?.controls?.nb_level ?? null);
  let nbLevelMax = $derived(nbLevelRange?.raw_max ?? 10);
  let nbLevelPercent = $derived(nbLevelRange !== null);
  /**
   * MOR-1421 — a plain presentation gate for `VfoSurface`'s radio-wide
   * dual-receiver chrome (the active-receiver readout, the dual-watch
   * toggle): both ask a question that has only one possible answer on a
   * single-receiver radio, so the operator preference is to hide them
   * entirely rather than show a permanent "MAIN" readout or a permanently
   * disabled toggle. Read straight off `runtime.caps` at this seam — same
   * precedent as `agcLabels`/`nbLevelMax` above — never inside `VfoSurface`
   * itself, which stays capability-blind by ADR (v3, MOR-1063) and receives
   * only this plain boolean.
   */
  let hasDualReceiver = $derived((runtime.caps?.receivers ?? 1) > 1);
  /**
   * MOR-1441 (review B5) — memoized across `pendingFrequencyHzCache`: this
   * `$derived` re-runs on ANY command-lifecycle mutation (`getCommandLifecycles()`
   * is one shared reactive array covering every intent, not just `set_freq`),
   * so an unrelated command's ack/timeout would otherwise mint a brand-new
   * `{MAIN?,SUB?}` object every time — per-keystroke prop-identity churn for
   * every consumer down the `VfoSurface`/`FrequencyDisplayInteractive` chain,
   * even when neither receiver's pending value actually changed. Returning
   * the SAME object when both values are unchanged lets Svelte's own
   * reference-equality check skip that downstream work.
   */
  type PendingFrequencyHzCache = {
    main: number | null; sub: number | null; value: Partial<Record<'MAIN' | 'SUB', number>>;
  };
  let pendingFrequencyHzCache: PendingFrequencyHzCache | null = null;
  function computePendingFrequencyHz(): Partial<Record<'MAIN' | 'SUB', number>> {
    const main = getTuningBurstFrequencyHz(0) ?? getPendingFrequencyHz(0);
    const sub = getTuningBurstFrequencyHz(1) ?? getPendingFrequencyHz(1);
    const cache: PendingFrequencyHzCache | null = pendingFrequencyHzCache;
    if (cache !== null && cache.main === main && cache.sub === sub) return cache.value;
    const result: Partial<Record<'MAIN' | 'SUB', number>> = {};
    if (main !== null) result.MAIN = main;
    if (sub !== null) result.SUB = sub;
    pendingFrequencyHzCache = { main, sub, value: result };
    return result;
  }
  /**
   * MOR-1441 — the pending (not-yet-confirmed) frequency target per
   * receiver, for `VfoSurface`'s digit control to render distinctly from
   * confirmed radio truth while a hot tuning burst is in flight. Read at
   * this seam (same "caps-echo display metadata" precedent as
   * `hasDualReceiver` above) so `VfoSurface` stays command-bus-blind,
   * receiving only the plain per-receiver value.
   */
  let pendingFrequencyHz = $derived(computePendingFrequencyHz());
  /**
   * MOR-1306. The RF-front-end intent vocabulary, composed from the SHIPPED
   * command bus rather than forked — same discipline as `rxAudioIntents`
   * above. `RF_FRONT_END_LEVEL_INTENT` maps the surface's field-addressed
   * `onLevelChange` onto the two real level handlers, mirroring
   * `TX_AUX_LEVEL_INTENT`.
   *
   * MOR-1447: `RfFrontEndSurface`'s `onLevelChange` reports the radio's own
   * normalized 0..1 reading verbatim (its own "RAW wire units, no rescale"
   * contract — `RfFrontEndSurface.svelte`'s file header) but the REAL
   * `onRfGainChange`/`onSquelchChange` dispatch a raw 0-255 wire integer and
   * refuse anything else (`Number.isSafeInteger` guard, `panel-commands.ts`).
   * Converting at THIS seam, not inside `semanticHandlers` itself, keeps
   * `bindSemanticSurfaceHandlers()`'s pinned "exact factory object, unreshaped"
   * contract (`semantic-surface-handler-binder.isolated.test.ts`) intact.
   * Unconverted, this was the MOR-1447 regression: an intermediate slider
   * drag (e.g. 0.34) silently failed the integer guard, so dragging only ever
   * landed on 0%/100% (the two values that already happen to be safe
   * integers).
   */
  const rfFrontEndIntents = semanticHandlers.rfFrontEnd;
  /**
   * MOR-1447 leg 2. The profile-declared RF/SQL control model — data-driven
   * from `[capabilities].rf_sql_control_model` in the rig TOML, read at this
   * seam straight off `runtime.caps`, same "caps-echo display metadata"
   * precedent as `hasDualReceiver`/`agcLabels` above. `RfFrontEndSurface`
   * itself renders whichever model this resolves to and stays otherwise
   * capability-blind; there is no vendor/model-name branch anywhere in this
   * file or in the surface.
   *
   * MOR-1676 part R: the slider value is already the raw int (the host moves
   * on the published `controls.rf_gain` / `controls.squelch` raw lattice),
   * so this seam dispatches it as is — no second scaling. On a radio that
   * publishes no raw range the host keeps the legacy normalized domain and
   * this seam converts exactly once, same as MOR-1447's original fix.
   */
  let rfSqlControlModel = $derived(runtime.caps?.rfSqlControlModel ?? 'separate');
  const rfFrontEndRawControlPublished = (key: 'rf_gain' | 'squelch'): boolean => {
    const entry = (runtime.caps?.controls as
      Record<string, { raw_min?: unknown; raw_max?: unknown }> | undefined)?.[key];
    return typeof entry?.raw_min === 'number' && Number.isSafeInteger(entry.raw_min)
      && typeof entry?.raw_max === 'number' && Number.isSafeInteger(entry.raw_max)
      && (entry.raw_max as number) > (entry.raw_min as number);
  };
  const RF_FRONT_END_LEVEL_INTENT: Record<RfFrontEndLevelField, (value: number) => void> = {
    rfGain: (value) => rfFrontEndIntents.onRfGainChange(
      rfFrontEndRawControlPublished('rf_gain') ? value : Math.round(value * 255)),
    squelch: (value) => rfFrontEndIntents.onSquelchChange(
      rfFrontEndRawControlPublished('squelch') ? value : Math.round(value * 255)),
  };
  /**
   * MOR-1308 (vocabulary slice 8B). The shipped RIT/XIT and scan command
   * vocabularies, composed unmodified — the O1 "one register, two gates"
   * behavior lives entirely in `makeRitXitHandlers()` already (both offset
   * handlers write `ritFreq` via the same `set_rit_frequency` command); this
   * wiring adds no re-derivation, only 1:1 plumbing.
   */
  const ritXitIntents = semanticHandlers.ritXit;
  const scanIntents = semanticHandlers.scan;
  /** MOR-2425 restore — `RitXitScanSurface`'s TYPE/SPAN/RESUME button groups
   * hide (not merely disable) unless the connected radio declares the
   * `scan` capability: `makeScanHandlers()` gates every scan intent on it,
   * but the `scan` view-model group itself is per-field "ever reported"
   * with no capability check (see that surface's own file header). Same
   * "caps-echo display metadata" seam as `hasDualReceiver` below. */
  let scanCapable = $derived(hasCapability('scan'));
  /** MOR-2535 follow-up: the width row's double-click takes the
   * radio-default reset path (`reset_filter_width`) only when the connected
   * radio's profile declares a writeable radio-default width code — the
   * derived `filter_width_radio_default` tag. Prop presence is the gate the
   * surface reads; the handler gates again on the same tag. */
  let filterWidthRadioDefault = $derived(hasCapability('filter_width_radio_default'));
  let scanTypeValues = $derived(runtime.caps?.scanTypeValues);
  let scanResumeValues = $derived(runtime.caps?.scanResumeValues);
  /**
   * MOR-1685 — profile-declared Manual Notch Width choices, read off
   * `runtime.caps` at this same seam and handed to the DSP surface as a
   * plain prop (`scanTypeValues` above is the precedent). `DspSurface` stays
   * capability-blind: a non-empty list renders the choice group, an empty
   * or absent list keeps the existing scalar.
   */
  let notchWidthChoices = $derived(runtime.caps?.notchWidthChoices);
  /** MOR-2729: the same seam as `notchWidthChoices` above (MOR-1685) —
   *  the break-in surface renders exactly the profile's published values,
   *  and `[]` means none at all (X6100, X6200). */
  let breakInChoices = $derived(runtime.caps?.breakInChoices);
  /** MOR-1731: consume the shared validated tri-state boundary. `undefined`
   * keeps legacy servers compatible; `null` is the adapter's fail-closed
   * result for present-but-unusable metadata. */
  let ritDomain = $derived(toRitXitProps(runtime.state, runtime.caps).ritDomain);
  /** MOR-3634: range and watts label of the RF power slider for the band the
   * active receiver is on. The slider's scale only: the value the user sets is
   * sent as chosen. */
  let rfPowerBandScale = $derived(rfPowerScale(runtime.state, runtime.caps));
  /**
   * MOR-6204 (Memory window). Memory channels are not in the MOR-1262
   * RadioViewModel vocabulary (the local catalogue is browser-side; the
   * radio's own stored channels come from `memoryRadio`/`memoryBook` below),
   * so the window reads `deriveMemoryPanelProps()` / `getMemoryHandlers()`
   * directly — the SAME panel-adapters singleton the old panel wired to, not
   * a second instance.
   */
  let memoryFacts = $derived(deriveMemoryPanelProps());
  const memoryHandlers = getMemoryHandlers();
  /** MOR-6204: the whole memory book of the radio, read for the new window. */
  const memoryBook = new MemoryBookController(memoryHandlers.fetchPage);
  let memoryReadable = $derived(runtime.caps?.capabilities?.includes('memory_read') ?? false);
  /**
   * MOR-6204: the radio place of the new Memory window — observed state only.
   * Null when the radio has no memory features at all. The number grid covers
   * a channel-addressed radio the listing cannot read; its bounds stay inside
   * the 1-99 range the `onRecall` number intent actually serves.
   *
   * The place is STICKY across a connection drop: `runtime.caps` going null
   * keeps the last radio place and its half-read book, so the window holds
   * its rows and reports the failure instead of vanishing (MOR-6204). A NEW
   * radio (or a connection whose memory layout differs) drops the book.
   */
  let memoryRadio = $state<MemoryWindowRadio | null>(null);
  /** The identity of the radio the book belongs to (MOR-6205): a change
   *  drops the book above — and the window closes its pending Store/Clear
   *  dialogs on the same change through the `radioKey` prop below. */
  let memoryRadioKey: string | null = $state(null);
  $effect(() => {
    const caps = runtime.caps;
    // The component-level reactive session mirror (kept by the
    // `subscribeControlSession` handler below), not a one-shot getter.
    const session = controlSession;
    // MOR-6204: the book and its recall callback belong to ONE authority —
    // the connection's provider generation and control-session epoch. While
    // the connection is lost the place stays sticky: the rows keep showing
    // but turn view-only (live: false), so a recall cannot hit a station of
    // the radio now on the wire, which the kept list no longer describes.
    // MOR-6203: the same shared rule the transport uses to refuse commands
    // (`isLiveRadioAvailable`) also gates liveness — an unplugged radio
    // (rigConnected/radioReady false) is view-only with the same notice,
    // and the book stays to go live again on return.
    const radioAvailable = isLiveRadioAvailable();
    const live = session.state === 'connected' && radioAvailable;
    // The effect both reads and writes `memoryRadio`/`memoryRadioKey` —
    // read them untracked so the writes below never re-trigger it.
    const prev = untrack(() => memoryRadio);
    const prevKey = untrack(() => memoryRadioKey);
    if (!caps) {
      if (prev !== null && prev.live) memoryRadio = { ...prev, live: false };
      return;
    }
    if (session.state !== 'connected') {
      if (prev !== null && prev.live) memoryRadio = { ...prev, live: false };
      return;
    }
    const memory = caps.memory;
    const readable = memoryReadable;
    // MOR-6205: the window's Store/Clear follow what the server publishes —
    // the same `memory_write` / `memory_clear` tags the old window's verbs
    // need — never the model name.
    const canStore = caps.capabilities.includes('memory_write');
    const canClear = caps.capabilities.includes('memory_clear');
    let numberSelect: MemoryWindowRadio['numberSelect'] = null;
    if (!readable && memory?.addressing === 'channel') {
      const first = Math.max(1, memory.firstChannel);
      const last = Math.min(99, memory.lastChannel);
      if (first <= last) numberSelect = { first, last };
    }
    // MOR-6205: a channel write with no memory section at all (the IC-905:
    // write, no read, no section) still gets the number grid — over the
    // old window's 1-99 range, the same bare select + write it sends.
    if (!readable && numberSelect === null && canStore) {
      numberSelect = { first: 1, last: 99 };
    }
    if (!readable && numberSelect === null) {
      if (prevKey !== null) {
        memoryBook.reset();
        memoryRadioKey = null;
      }
      memoryRadio = null;
      return;
    }
    // A NEW authority — another provider generation or control session, also
    // another radio of the same layout — drops the book and starts a fresh
    // read; the old rows never serve the new connection.
    const key = [
      caps.model,
      String(caps.providerGeneration),
      String(session.epoch),
      memory?.addressing ?? '',
      memory?.firstGroup ?? '',
      memory?.lastGroup ?? '',
      memory?.firstChannel ?? '',
      memory?.lastChannel ?? '',
    ].join('|');
    if (!live) {
      // Session connected but the radio unavailable: an unchanged radio
      // keeps the place and the book, only marked not live. A changed
      // radio (or no place yet) falls through to the normal path with
      // `live: false`, so the old book is reset and nothing of the old
      // radio stays; a radio with no memory features clears the place.
      if (prev !== null && key === prevKey) {
        if (prev.live) memoryRadio = { ...prev, live: false };
        return;
      }
    }
    if (key !== prevKey) {
      memoryBook.reset(); // a radio or connection change drops the book
      memoryRadioKey = key;
    }
    // MOR-6205: the Store/Clear read-back of the chosen slot — the same
    // single-channel read the pre-write probe makes (the server defaults a
    // group-less read to the profile's first group). A channel-addressed
    // radio without a list reads back exactly like a grouped one; a radio
    // the server cannot read at all (404 "no memory listing") keeps the
    // "sent" verdict instead (panel-commands).
    const readSlot = async (group: number | null, channel: number) => {
      if (key !== memoryRadioKey) return null;
      const page = group !== null
        ? await memoryHandlers.fetchPage({ group, start: channel, count: 1 })
        : await memoryHandlers.fetchPage({ start: channel, count: 1 });
      return key === memoryRadioKey ? page.entries[0] ?? null : null;
    };
    // MOR-6205: the Store dialog's probe of a slot the book does not know
    // (a number-grid channel, or a group or page not read yet) — the same
    // single read as the read-back above.
    const probeSlot = async (group: number | null, channel: number) => readSlot(group, channel);
    memoryRadio = {
      name: caps.model,
      readable,
      numberSelect,
      book: memoryBook,
      live,
      onTune: memoryHandlers.onRecallListed,
      onTuneNumber: memoryHandlers.onRecall,
      canStore,
      canClear,
      onStore: (request) => requestRadioStore(request, readSlot),
      onProbeSlot: probeSlot,
      onClear: (request) => requestRadioClear(request, readSlot),
    };
  });
  // MOR-5861: the memory tag names a recalled channel from the list it came from.
  $effect(() => publishMemoryNames(memoryBook.entries));
  /** The radio's observed memory channel; the group is unreported, never guessed. */
  let memoryRx = $derived.by(() => {
    const state = runtime.state;
    if (state?.tuningSource !== 'memory') return null;
    const channel = state.memoryChannel;
    return typeof channel === 'number' && Number.isSafeInteger(channel) ? { group: null, channel } : null;
  });
  /** The observed VFO for the local place's mark; unknown identity tunes nothing. */
  let memoryVfo = $derived.by(() => memoryFacts.vfoIdentityKnown
    ? { frequencyHz: memoryFacts.activeFreqHz, mode: memoryFacts.activeMode }
    : null);
  /**
   * MOR-6204: tuning the VFO to a local catalogue channel through the shipped
   * absolute VFO + mode intents (the same `tuneFrequency` every digit path
   * funnels through). The active receiver gates it, exactly like `selectBand`.
   * MOR-6388: `localTuneBlockedReason` is that gate for the row and the send
   * alike, so a row that would send nothing is off and says why.
   */
  let localTuneReceiver = $derived.by(() => {
    const active = toRadioViewModel(runtime.state, runtime.caps)?.activeReceiver;
    return active?.status === 'known' ? active.receiver : null;
  });
  let localTuneBlockedReason = $derived.by(() =>
    controlSession.state !== 'connected' || !isLiveRadioAvailable()
      ? 'core.memory.window.tuneOffline' : getLocalTuneBlockedReason(localTuneReceiver),
  );
  function tuneLocalChannel(frequencyHz: number, mode: string): boolean {
    if (!Number.isFinite(frequencyHz) || typeof mode !== 'string' || mode.length === 0) return false;
    const receiver = localTuneReceiver;
    if (receiver === null || localTuneBlockedReason !== null) return false;
    tuneFrequency(receiver, frequencyHz, 'jump');
    vfo.onModeChange(mode, receiver === 'MAIN' ? 0 : 1);
    return true;
  }
  /**
   * MOR-1310 (slice 9B). The CW intent vocabulary, composed from the SHIPPED
   * `makeCwPanelHandlers` rather than forked. MOR-1606 wires its existing
   * RX-assisted frequency-correction intent only when the same CW + audio +
   * audio-FFT facts that guard the handler are present. Nothing here keys —
   * exactly one `<RxTxSurface>` stays the key/unkey authority (decomposition R9).
   */
  const cwIntents = semanticHandlers.cw;
  let breakInDelayFeedback = $derived(getBreakInDelayControlFeedback());
  let breakInDelaySteps = $derived(controlDisplaySteps(runtime.caps, 'break_in_delay'));
  let autoTuneAvailable = $derived(
    runtime.caps?.capabilities.includes('cw') === true
      && runtime.caps?.capabilities.includes('audio') === true
      && runtime.caps?.audioFftAvailable === true,
  );
  const CW_LEVEL_INTENT: Record<CwLevelField, (value: number) => void> = {
    keyerSpeed: cwIntents.onKeySpeedChange, pitchHz: cwIntents.onCwPitchChange,
    breakInDelay: cwIntents.onBreakInDelayChange,
  };
  /**
   * MOR-1311 (slice 11B, LAST of the vocabulary program). The shipped
   * scope-toolbar/popover command vocabulary, composed unmodified — the two
   * maps keep the pure surface field-addressed, same precedent as
   * `TX_AUX_*_INTENT`/`DSP_*_INTENT` above.
   */
  const scopeIntents = semanticHandlers.scopeControls;
  const SCOPE_TOGGLE_INTENT: Record<ScopeToggleField, (next: boolean) => void> = {
    hold: scopeIntents.onHoldChange, dual: scopeIntents.onDualChange,
    duringTx: scopeIntents.onDuringTxChange, vbwNarrow: scopeIntents.onVbwChange,
  };
  const SCOPE_CHOICE_INTENT: Record<ScopeChoiceField, (value: number) => void> = {
    mode: scopeIntents.onModeChange, edge: scopeIntents.onEdgeChange,
    centerType: scopeIntents.onCenterTypeChange, rbw: scopeIntents.onRbwChange,
    receiver: scopeIntents.onReceiverChange,
  };
  const tx = getManagedAppTxController();

  let txState = $state.raw(tx.snapshot());
  let stationSubscriber: Parameters<SubscribeStationMeterAuthority>[0] | null = null;
  let stationControl: ControlAuthorityPublication | null = null;

  const stationSession = (
    publication: ControlAuthorityPublication,
  ): MeterContinuitySession | null => publication.session.state === 'connected'
    && Number.isSafeInteger(publication.session.epoch)
    && publication.session.epoch >= 0
    ? { controlSessionEpoch: publication.session.epoch }
    : null;

  function publishStationMeters(): void {
    if (stationSubscriber === null || stationControl === null) return;
    const publication: StationMeterAuthorityPublication = {
      view: projectRadioView(stationControl.state, stationControl.caps, true),
      session: stationSession(stationControl),
    };
    stationSubscriber(publication);
  }

  const subscribeStationMeterAuthority: SubscribeStationMeterAuthority = (subscriber) => {
    if (stationSubscriber !== null) throw new Error('Station meter authority already subscribed');
    stationSubscriber = subscriber;
    try {
      const stop = runtime.subscribeControlAuthority((publication) => {
        if (stationSubscriber !== subscriber) return;
        stationControl = publication;
        publishStationMeters();
      });
      let active = true;
      return () => {
        if (!active) return;
        active = false;
        if (stationSubscriber === subscriber) {
          stationSubscriber = null;
          stationControl = null;
        }
        stop();
      };
    } catch (error) {
      if (stationSubscriber === subscriber) {
        stationSubscriber = null;
        stationControl = null;
      }
      throw error;
    }
  };

  const stopWatchingTx = tx.subscribe((next) => {
    txState = next;
    publishStationMeters();
  });

  onDestroy(() => {
    stopWatchingTx();
    // Presentation replacement does not alter canonical server TX intent.
    // MOR-6204: the window's open state is module-shared, so a destroyed
    // host closes it — otherwise the next mount shows it open and reads
    // the radio at once.
    closeMemoryWindow();
  });

  let rxAudioSnapshot = $derived({
    muted: runtime.audio.muted,
    rxEnabled: runtime.audio.rxEnabled,
    volume: runtime.audio.volume,
    connected: runtime.connectionAudio,
    streaming: runtime.rxAudioStreaming,
    rxAttemptFailed: runtime.audio.rxAttemptFailed,
    rxSilent: runtime.rxSilent,
    routing: runtime.audioRouting == null ? null : {
      focus: runtime.audioRouting.focus,
      splitStereo: runtime.audioRouting.split_stereo,
    },
  });
  let rxAudioRoutingGains = $derived.by(() => {
    const routing = runtime.audioRouting;
    return routing !== null
      && typeof routing?.main_gain_db === 'number' && Number.isFinite(routing.main_gain_db)
      && typeof routing?.sub_gain_db === 'number' && Number.isFinite(routing.sub_gain_db)
      ? { main: routing.main_gain_db, sub: routing.sub_gain_db }
      : null;
  });

  /**
   * MOR-1312 (slice 12B) — the App-owned scope-display snapshot the
   * `scopeDisplay` facts are read against (MOR-1301's FIFTH adapter
   * argument). Every member is state this layer already holds — nothing
   * here opens, starts or probes the scope resource (MOR-972 P0); scope
   * lifetime stays App-owned (MOR-1058), same discipline `rxAudioSnapshot`
   * above uses for audio.
   *
   * `...runtime.defaultScopeStatus` spreads `source`/`available`/
   * `resourceSelected`/`demand`/`lifecycle`/`transport`/`frameSeen` verbatim
   * — the field-name mirroring `ScopeDisplaySnapshot`'s own doc comment
   * documents. `isPoweredOff` is the status bar's own override input
   * (`StatusBar.svelte`'s `isPoweredOff`), read from the SAME
   * `runtime.radioPowerOn` getter rather than re-derived. `hardwareConnected`
   * is the MOR-1312 addition (MOR-1352 finding) — `runtime.scope`'s own
   * hardware-transport flag, independent of `source`.
   */
  let scopeDisplaySnapshot = $derived({
    ...runtime.defaultScopeStatus,
    isPoweredOff: runtime.radioPowerOn === false,
    hardwareConnected: runtime.scope.hardwareScopeConnected,
  });

  let lastProjectedView: RadioViewModel | null = null;
  let radioViewProjectionVersion = $state(0);

  /**
   * Every authority host receives the same immutable radio/capability pair.
   * `toRadioViewModel` memoizes on its argument identities and reuses the
   * unchanged parts of its previous result (MOR-4213), so the canonical view
   * and every host projection of one pair share one derivation, and a
   * delivery that changes no visible fact yields the same view object.
   */
  function projectRadioView(
    state: ControlAuthorityPublication['state'], caps: ControlAuthorityPublication['caps'],
    publishCanonical = false,
  ): RadioViewModel | null {
    const view = guardRadioViewModel(
      toRadioViewModel(state, caps, txState, rxAudioSnapshot, scopeDisplaySnapshot),
    );
    if (view !== lastProjectedView) {
      lastProjectedView = view;
      if (publishCanonical) radioViewProjectionVersion += 1;
    }
    return view;
  }

  // Belt-and-braces contract pin: two compile-time links (the adapter's own
  // return-type annotation, MOR-1065 ruling 2, and this variable's own type)
  // plus one dev-only runtime link, MOR-2040's `guardRadioViewModel` — it
  // runs the real `validateRadioViewModel` whenever `import.meta.env.DEV` is
  // true, so a value that type-checks but breaks a structural or cross-field
  // invariant still throws here instead of reaching the surfaces below
  // silently. Dead code in a production build; see `radio-view-model-guard.ts`.
  // MOR-1262 slice 2A: the managed server snapshot is the THIRD argument — the
  // meter facts read their TX relevance from it and never from `state.ptt`
  // (invariant R9). Without it the adapter emits no `meters` group at all.
  // MOR-1279 slice 3B: the RX-audio snapshot is the FOURTH.
  // MOR-1312 slice 12B: the scope-display snapshot is the FIFTH.
  let canonicalView: RadioViewModel | null = $derived.by(() => {
    radioViewProjectionVersion;
    return projectRadioView(runtime.state, runtime.caps);
  });
  let rxAudioInstrumentPresentation = $derived({
    state: runtime.state,
    caps: runtime.caps,
    session: runtime.controlSession,
    rxAudioTarget: { muted: runtime.audio.muted, rxEnabled: runtime.audio.rxEnabled },
    rxAudio: canonicalView?.rxAudio,
  });

  type ScopeFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
    activeReceiver: 'MAIN' | 'SUB' | 'unknown';
    activeSlots: readonly string[];
  }>;
  type TxAuxFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
  }>;
  type DspFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
    activeReceiver: 'MAIN' | 'SUB' | 'unknown';
  }>;
  /** MOR-2425 RF-B — same shape as `DspFiniteAuthority`: preamp/attenuator/
   *  DIGI-SEL/IP+ are per-receiver finite fields, same as DSP's. */
  type RfFrontEndFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
    activeReceiver: 'MAIN' | 'SUB' | 'unknown';
  }>;
  /** MOR-2425 RX-B/RX-C — same shape as `RfFrontEndFiniteAuthority`: monitor
   *  mode/routing focus/routing split/MOD-input source are per-receiver
   *  finite fields, same as RF-front-end's. */
  type RxAudioFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
    activeReceiver: 'MAIN' | 'SUB' | 'unknown';
  }>;
  type FilterFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
    activeReceiver: 'MAIN' | 'SUB' | 'unknown';
  }>;
  type BandFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
    activeReceiver: 'MAIN' | 'SUB' | 'unknown';
  }>;
  type RitXitFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
    activeReceiver: 'MAIN' | 'SUB' | 'unknown';
  }>;
  type VfoFiniteAuthority = Readonly<{
    sessionEpoch: number;
    providerGeneration: number;
    topologyId: string;
  }>;
  const slotIdentity = (slot: VfoSlot): string => {
    if (slot.kind === 'slotted') return `slotted:${slot.id}`;
    if (slot.kind === 'relative') return `relative:${slot.role}`;
    return slot.kind;
  };
  function scopeFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): ScopeFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    if (model?.scopeControls === undefined) return null;
    const receivers = [...new Set(model.vfos.map(vfo => vfo.receiver))];
    return Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
      activeReceiver: model.activeReceiver.status === 'known'
        ? model.activeReceiver.receiver : 'unknown',
      activeSlots: Object.freeze(receivers.map((receiver) => {
        const active = model.vfos.filter(vfo => vfo.receiver === receiver && vfo.isActiveSlot);
        return active.length === 1
          ? `${receiver}:${slotIdentity(active[0]!.slot)}` : `${receiver}:unknown`;
      })),
    });
  }
  function txAuxFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): TxAuxFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    return model?.txAux === undefined ? null : Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
    });
  }
  function dspFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): DspFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    if (model?.dsp === undefined) return null;
    return Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
      activeReceiver: model.activeReceiver.status === 'known'
        ? model.activeReceiver.receiver : 'unknown',
    });
  }
  function rfFrontEndFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): RfFrontEndFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    if (model?.rfFrontEnd === undefined) return null;
    return Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
      activeReceiver: model.activeReceiver.status === 'known'
        ? model.activeReceiver.receiver : 'unknown',
    });
  }
  /** MOR-2425 RX-B/RX-C. `deriveRxAudio`'s group-existence gate (`hasAfLevel`
   *  / `hasLiveAudio` / `hasDualRx` / `hasModInput`) reads only `caps` — it
   *  bails on `!audio` only when the snapshot argument itself is nullish, and
   *  the module-level `rxAudioSnapshot` above is always a populated record,
   *  never null — so passing it here (rather than a per-publication audio
   *  snapshot) still gives a structurally correct existence check without
   *  making this authority depend on live session/volume churn, the same
   *  "existence, not session state" contract `rfFrontEndFiniteAuthority`
   *  above already keeps for its own group. */
  function rxAudioFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): RxAudioFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    if (model?.rxAudio === undefined) return null;
    return Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
      activeReceiver: model.activeReceiver.status === 'known'
        ? model.activeReceiver.receiver : 'unknown',
    });
  }
  function vfoFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): VfoFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    return model === null ? null : Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
    });
  }
  function filterFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): FilterFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    // MOR-2425 F1-C2: widened from `model?.modeFilter === undefined` alone so
    // a passband-only radio (Filter Shape/DATA, no mode/filter group) still
    // gets a valid Filter authority — the same lane now serves both groups.
    if (model?.modeFilter === undefined && model?.filterPassband === undefined) return null;
    return Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
      activeReceiver: model.activeReceiver.status === 'known'
        ? model.activeReceiver.receiver : 'unknown',
    });
  }
  function bandFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): BandFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    if (model?.band === undefined) return null;
    return Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
      activeReceiver: model.activeReceiver.status === 'known'
        ? model.activeReceiver.receiver : 'unknown',
    });
  }
  function ritXitFiniteAuthority(
    state: typeof runtime.state,
    caps: typeof runtime.caps,
    session: typeof runtime.controlSession,
    model: RadioViewModel | null,
  ): RitXitFiniteAuthority | null {
    const stateGeneration = state?.providerGeneration;
    const capsGeneration = caps?.providerGeneration;
    if (session.state !== 'connected' || !Number.isSafeInteger(session.epoch) || session.epoch < 0
      || !Number.isSafeInteger(stateGeneration) || stateGeneration! < 0
      || stateGeneration !== capsGeneration) return null;
    if (model?.ritXit === undefined) return null;
    return Object.freeze({
      sessionEpoch: session.epoch,
      providerGeneration: stateGeneration as number,
      topologyId: model.topologyId,
      activeReceiver: model.activeReceiver.status === 'known'
        ? model.activeReceiver.receiver : 'unknown',
    });
  }
  const sameScopeFiniteAuthority = (
    left: ScopeFiniteAuthority | null | undefined,
    right: ScopeFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
        && left.activeReceiver === right.activeReceiver
        && left.activeSlots.length === right.activeSlots.length
        && left.activeSlots.every((slot, index) => slot === right.activeSlots[index])
  );
  const sameTxAuxFiniteAuthority = (
    left: TxAuxFiniteAuthority | null | undefined,
    right: TxAuxFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
  );
  const sameDspFiniteAuthority = (
    left: DspFiniteAuthority | null | undefined,
    right: DspFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
        && left.activeReceiver === right.activeReceiver
  );
  const sameRfFrontEndFiniteAuthority = (
    left: RfFrontEndFiniteAuthority | null | undefined,
    right: RfFrontEndFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
        && left.activeReceiver === right.activeReceiver
  );
  const sameRxAudioFiniteAuthority = (
    left: RxAudioFiniteAuthority | null | undefined,
    right: RxAudioFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
        && left.activeReceiver === right.activeReceiver
  );
  const sameVfoFiniteAuthority = (
    left: VfoFiniteAuthority | null | undefined,
    right: VfoFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
  );
  const sameFilterFiniteAuthority = (
    left: FilterFiniteAuthority | null | undefined,
    right: FilterFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
        && left.activeReceiver === right.activeReceiver
  );
  const sameBandFiniteAuthority = (
    left: BandFiniteAuthority | null | undefined,
    right: BandFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
        && left.activeReceiver === right.activeReceiver
  );
  const sameRitXitFiniteAuthority = (
    left: RitXitFiniteAuthority | null | undefined,
    right: RitXitFiniteAuthority | null,
  ): boolean => left !== undefined && (
    left === null || right === null ? left === right
      : left.sessionEpoch === right.sessionEpoch
        && left.providerGeneration === right.providerGeneration
        && left.topologyId === right.topologyId
        && left.activeReceiver === right.activeReceiver
  );
  const readSelectedFiniteAppearance = 'getSelectedFiniteControlAppearance' in componentKitActivation
    ? componentKitActivation.getSelectedFiniteControlAppearance : undefined;
  const selectedFiniteAppearance = readSelectedFiniteAppearance?.();
  let finiteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let txAuxFiniteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let dspFiniteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let rfFrontEndFiniteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let rxAudioFiniteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let vfoFiniteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let filterFiniteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let bandFiniteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let ritXitFiniteRendererContext = $state.raw<FiniteRendererContext | null>(null);
  let lastScopeFiniteAuthority: ScopeFiniteAuthority | null | undefined;
  let lastTxAuxFiniteAuthority: TxAuxFiniteAuthority | null | undefined;
  let lastDspFiniteAuthority: DspFiniteAuthority | null | undefined;
  let lastRfFrontEndFiniteAuthority: RfFrontEndFiniteAuthority | null | undefined;
  let lastRxAudioFiniteAuthority: RxAudioFiniteAuthority | null | undefined;
  let lastVfoFiniteAuthority: VfoFiniteAuthority | null | undefined;
  let lastFilterFiniteAuthority: FilterFiniteAuthority | null | undefined;
  let lastBandFiniteAuthority: BandFiniteAuthority | null | undefined;
  let lastRitXitFiniteAuthority: RitXitFiniteAuthority | null | undefined;
  const unsubscribeScopeFiniteAuthority = runtime.subscribeControlAuthority((publication) => {
      // One authority publication has one immutable state/capability pair.
      // Project it once: every finite instrument below needs only a different
      // group-existence slice of the same canonical view model.
      const authorityView = projectRadioView(publication.state, publication.caps, true);
      const next = scopeFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameScopeFiniteAuthority(lastScopeFiniteAuthority, next)) {
        lastScopeFiniteAuthority = next;
        finiteRendererContext = next === null ? null : createFiniteRendererContext();
      }
      const nextTxAux = txAuxFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameTxAuxFiniteAuthority(lastTxAuxFiniteAuthority, nextTxAux)) {
        lastTxAuxFiniteAuthority = nextTxAux;
        txAuxFiniteRendererContext = nextTxAux === null ? null : createFiniteRendererContext();
      }
      const nextDsp = dspFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameDspFiniteAuthority(lastDspFiniteAuthority, nextDsp)) {
        lastDspFiniteAuthority = nextDsp;
        dspFiniteRendererContext = nextDsp === null ? null : createFiniteRendererContext();
      }
      const nextRfFrontEnd = rfFrontEndFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameRfFrontEndFiniteAuthority(lastRfFrontEndFiniteAuthority, nextRfFrontEnd)) {
        lastRfFrontEndFiniteAuthority = nextRfFrontEnd;
        rfFrontEndFiniteRendererContext = nextRfFrontEnd === null ? null : createFiniteRendererContext();
      }
      const nextRxAudio = rxAudioFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameRxAudioFiniteAuthority(lastRxAudioFiniteAuthority, nextRxAudio)) {
        lastRxAudioFiniteAuthority = nextRxAudio;
        rxAudioFiniteRendererContext = nextRxAudio === null ? null : createFiniteRendererContext();
      }
      const nextVfo = vfoFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameVfoFiniteAuthority(lastVfoFiniteAuthority, nextVfo)) {
        lastVfoFiniteAuthority = nextVfo;
        vfoFiniteRendererContext = nextVfo === null ? null : createFiniteRendererContext();
      }
      const nextFilter = filterFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameFilterFiniteAuthority(lastFilterFiniteAuthority, nextFilter)) {
        lastFilterFiniteAuthority = nextFilter;
        filterFiniteRendererContext = nextFilter === null ? null : createFiniteRendererContext();
      }
      const nextBand = bandFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameBandFiniteAuthority(lastBandFiniteAuthority, nextBand)) {
        lastBandFiniteAuthority = nextBand;
        bandFiniteRendererContext = nextBand === null ? null : createFiniteRendererContext();
      }
      const nextRitXit = ritXitFiniteAuthority(
        publication.state, publication.caps, publication.session, authorityView,
      );
      if (!sameRitXitFiniteAuthority(lastRitXitFiniteAuthority, nextRitXit)) {
        lastRitXitFiniteAuthority = nextRitXit;
        ritXitFiniteRendererContext = nextRitXit === null ? null : createFiniteRendererContext();
      }
    });
  onDestroy(() => unsubscribeScopeFiniteAuthority?.());
  let scopeFiniteRendererSelection = $derived(selectedFiniteAppearance === undefined
    ? {} : { finiteAppearance: selectedFiniteAppearance, rendererContext: finiteRendererContext });
  let txAuxFiniteRendererSelection = $derived(selectedFiniteAppearance === undefined
    ? {} : {
      finiteAppearance: selectedFiniteAppearance, rendererContext: txAuxFiniteRendererContext,
    });
  let dspFiniteRendererSelection = $derived(selectedFiniteAppearance === undefined
    ? {} : {
      finiteAppearance: selectedFiniteAppearance, rendererContext: dspFiniteRendererContext,
    });
  let rfFrontEndFiniteRendererSelection = $derived(selectedFiniteAppearance === undefined
    ? {} : {
      finiteAppearance: selectedFiniteAppearance, rendererContext: rfFrontEndFiniteRendererContext,
    });
  let rxAudioFiniteRendererSelection = $derived(selectedFiniteAppearance === undefined
    ? {} : {
      finiteAppearance: selectedFiniteAppearance, rendererContext: rxAudioFiniteRendererContext,
    });
  let vfoFiniteRendererSelection = $derived(externalPresentation !== null
    ? {
      finiteAppearance: externalPresentation.record.appearances.finite,
      rendererContext: vfoFiniteRendererContext,
    }
    : selectedFiniteAppearance === undefined
      ? {}
      : { finiteAppearance: selectedFiniteAppearance, rendererContext: vfoFiniteRendererContext });
  let filterFiniteRendererSelection = $derived(selectedFiniteAppearance === undefined
    ? {} : {
      finiteAppearance: selectedFiniteAppearance, rendererContext: filterFiniteRendererContext,
    });
  let bandFiniteRendererSelection = $derived(selectedFiniteAppearance === undefined
    ? {} : {
      finiteAppearance: selectedFiniteAppearance, rendererContext: bandFiniteRendererContext,
    });
  let ritXitFiniteRendererSelection = $derived(selectedFiniteAppearance === undefined
    ? {} : {
      finiteAppearance: selectedFiniteAppearance, rendererContext: ritXitFiniteRendererContext,
    });

  // ── Shared scope stream wiring (MOR-4270) ──
  // One shared stream per page (the controller owns the channels); this
  // wiring binds authority and geometry; leaves subscribe to pixels directly.
  //
  // MOR-2442 — a bare consumer passes `scopeManaged` instead of `children`,
  // so hardware detection must not demand the hosted snippet.
  let scopeFrameSource = $derived(
    displayFrameSource ?? (displayAudioScope && runtime.caps?.audioFftAvailable ? 'audio-fft'
      : (hostedChildren !== undefined || scopeManaged)
        && getScopeSource() === 'hardware' ? 'hardware' : undefined),
  );
  let managedScope = $derived(
    scopeFrameSource === 'hardware'
      && (hostedChildren !== undefined || (regions && regionContent !== undefined) || scopeManaged),
  );
  let scopeDemanded = $state(true);
  let scopePassband = $state.raw(EMPTY_SCOPE_PASSBAND_DISPLAY);
  let scopeGeometry = $state.raw<ScopeGeometry | null>(null);
  let stopScopeReceipt: (() => void) | undefined;
  let scopeStream = $derived.by(() => scopeFrameSource === undefined ? null
    : runtime.scope.stream(scopeFrameSource === 'audio-fft' ? 'audio_fft' : 'hardware'));
  let audioScopeStream = $derived(scopeFrameSource === 'audio-fft' ? scopeStream
    : displayAudioScope && runtime.caps?.audioFftAvailable ? runtime.scope.stream('audio_fft') : null);
  $effect(() => {
    if (!audioScopeStream || scopeFrameSource === 'audio-fft') return;
    const lease = presentationResources.acquire('audio-fft', 'SemanticRadioSurfaces.audioInset');
    return () => { presentationResources.release(lease); };
  });

  function refreshScopePassband(): void {
    if (!managedScope && untrack(() => scopePassband === EMPTY_SCOPE_PASSBAND_DISPLAY)) {
      untrack(() => { managedScopeRegion = undefined; });
      return;
    }
    const active = canonicalView?.vfos.filter(vfo => vfo.isActive) ?? [];
    const vfo = active.length === 1 ? active[0] : null;
    // The selected relative VFO uses the receiver-level passband readings.
    const selection = vfo && (vfo.slot.kind === 'slotted' || vfo.slot.kind === 'unslotted'
        || (vfo.slot.kind === 'relative' && vfo.slot.role === 'selected'))
      ? { receiver: vfo.receiver, slot: vfo.slot.kind === 'slotted' ? vfo.slot.id : 'single' as const } : null;
    const stream = scopeStream;
    const authority = scopeAuthority;
    const facts = stream && authority && managedScope && scopeDemanded
      ? {
        source: stream.kind,
        receiver: authority.receiver === 'SUB' ? 1 : 0,
        providerGeneration: authority.providerGeneration,
        transportEpoch: stream.sessionEpoch,
        demanded: runtime.scope.snapshotHealth(scopeFrameSource === 'audio-fft' ? 'audio_fft' : 'hardware').demanded,
        transport: runtime.scope.snapshotHealth(scopeFrameSource === 'audio-fft' ? 'audio_fft' : 'hardware').transport,
        geometry: scopeGeometry,
        lastFrameHasPixels: stream.lastFrameHasPixels,
        receipt: stream.geometryReceipt,
      } : null;
    scopePassband = untrack(() => projectScopePassbandDisplay(scopePassband,
      { state: runtime.state, caps: runtime.caps, selection, session: controlSession, frame: facts }));
    untrack(() => {
      managedScopeRegion = managedScopeRegionValue;
      stopScopeReceipt?.();
      stopScopeReceipt = undefined;
      const floor = scopePassband.floors?.receipt;
      if (!stream || !managedScope || !scopeDemanded || !authority
        || scopePassband.display.state !== 'unknown' || floor === undefined || stream.geometryReceipt > floor) return;
      stopScopeReceipt = stream.subscribeNextGeometry(floor, geometry => {
        stopScopeReceipt = undefined;
        scopeGeometry = geometry;
        untrack(refreshScopePassband);
      });
    });
  }
  function setManagedScopeDemand(enabled: boolean): void {
    scopeDemanded = enabled;
    untrack(refreshScopePassband);
  }
  let managedScopeRegionValue: ManagedScopeRegion | undefined = $derived.by(() => {
    if (!managedScope) return undefined;
    return { passband: scopePassband.display, demanded: scopeDemanded, setDemand: setManagedScopeDemand,
      geometryAdmitted: scopeAuthority !== null || runtime.caps?.vfoReadback === 'none' };
  });

  let scopeAuthority = $derived.by(() => {
    const source = scopeFrameSource;
    const stateGeneration = runtime.state?.providerGeneration;
    const capsGeneration = runtime.caps?.providerGeneration;
    const receiver = canonicalView?.activeReceiver;
    return source !== undefined && receiver?.status === 'known'
      && typeof stateGeneration === 'number'
      && Number.isSafeInteger(stateGeneration)
      && stateGeneration >= 0
      && typeof capsGeneration === 'number'
      && Number.isSafeInteger(capsGeneration)
      && capsGeneration >= 0
      && stateGeneration === capsGeneration
      ? { source, receiver: receiver.receiver, providerGeneration: stateGeneration }
      : null;
  });
  let scopeLeaseQualified = $derived(scopeAuthority !== null || (
    runtime.caps?.vfoReadback === 'none'
      && Number.isSafeInteger(runtime.state?.providerGeneration)
      && (runtime.state?.providerGeneration ?? -1) >= 0
      && runtime.state?.providerGeneration === runtime.caps?.providerGeneration
  ));

  $effect(() => {
    const source = scopeFrameSource;
    if (source === undefined) return;
    const authority = scopeAuthority;
    const noReadback = runtime.caps?.vfoReadback === 'none';
    const generation = runtime.state?.providerGeneration;
    const matchingGeneration = generation === runtime.caps?.providerGeneration;
    const secondaryAudio = audioScopeStream !== null && source !== 'audio-fft';
    const observedMode = canonicalView?.scopeControls?.mode.reading;
    untrack(() => {
      runtime.scope.setFrameAuthority((authority || noReadback)
        && typeof generation === 'number' && matchingGeneration
        ? { source: source === 'audio-fft' ? 'audio_fft' : 'hardware',
          receiver: source === 'audio-fft' ? null : authority?.receiver === 'MAIN' ? 0 : authority?.receiver === 'SUB' ? 1 : null,
          providerGeneration: generation } : null, secondaryAudio ? ['audio_fft'] : []);
      if (observedMode?.status === 'known') runtime.scope.stream(source === 'audio-fft' ? 'audio_fft' : 'hardware').setMode(observedMode.value);
    });
  });

  $effect(() => {
    const stream = scopeStream;
    untrack(() => {
      scopeGeometry = null;
    });
    if (!stream) return;
    const stopGeometry = stream.geometry.subscribe((geometry) => { scopeGeometry = geometry; });
    return stopGeometry;
  });
  // Bind identity before projection so a provider/receiver transition cannot
  // briefly admit cached geometry and retire fresh observations against it.
  $effect(refreshScopePassband);

  // MOR-3094 unified: the SRS owns the demand for every managed mount,
  // including unknown-receiver radios — the wildcard slot displays the
  // frames while every receiver-dependent projection stays closed.
  $effect(() => {
    const source = scopeFrameSource;
    if (source === undefined || (managedScope && (!scopeDemanded || !scopeLeaseQualified))) return;
    const resource = source === 'audio-fft' ? 'audio-fft' : 'hardware-scope';
    const lease = presentationResources.acquire(resource, 'SemanticRadioSurfaces.readonlyDisplay');
    let active = true;
    return () => {
      if (!active) return;
      active = false;
      presentationResources.release(lease);
    };
  });

  let pbtPresentation: PbtPresentationState = $state(EMPTY_PBT_PRESENTATION);
  // A disconnect makes every currently-held PBT observation prior-session
  // evidence. Floors are per provider/receiver/field: monotonic markers are
  // only comparable inside one provider generation and receiver stream.
  let pbtObservationFloors = $state(new Map<string, number>());
  let view = $state<RadioViewModel | null>(null);
  const receiveBandSegments = $derived(getReceiveBandPlanSegments());
  const readControlSession = 'controlSession' in runtime ? () => runtime.controlSession : undefined;
  const subscribeControlSession = 'subscribeControlSession' in runtime ? runtime.subscribeControlSession : undefined;
  let controlSession = $state(readControlSession?.() ?? { state: 'disconnected' as const, epoch: -1 });
  let meterContinuitySession: MeterContinuitySession | null = $derived(
    controlSession.state === 'connected'
      && Number.isSafeInteger(controlSession.epoch) && controlSession.epoch >= 0
      ? { controlSessionEpoch: controlSession.epoch } : null,
  );
  const pbtFloorKey = (generation: number, receiver: 'MAIN' | 'SUB', field: PbtField) =>
    `${generation}:${receiver}:${field}`;
  const unsubscribePbtSession = subscribeControlSession?.((next) => {
    if (next.state !== 'connected' || next.epoch !== controlSession.epoch) {
      pbtPresentation = EMPTY_PBT_PRESENTATION;
      const generation = runtime.state?.providerGeneration;
      if (Number.isSafeInteger(generation)) for (const receiver of ['MAIN', 'SUB'] as const) {
        for (const field of ['pbtInner', 'pbtOuter'] as const) {
          const marker = runtime.state?.fieldStatus?.[`${receiver.toLowerCase()}.${field}`]?.lastObservedMonotonic;
          if (typeof marker === 'number' && Number.isFinite(marker) && marker >= 0) {
            const key = pbtFloorKey(generation as number, receiver, field);
            pbtObservationFloors.set(key, Math.max(pbtObservationFloors.get(key) ?? -1, marker as number));
          }
        }
      }
    }
    controlSession = next;
    untrack(refreshScopePassband);
  });
  onDestroy(() => { unsubscribePbtSession?.(); stopScopeReceipt?.(); });
  const pbtEvidence = (): PbtPresentationEvidence => {
    const state = runtime.state, session = controlSession, generation = state?.providerGeneration;
    const receiver = canonicalView?.activeReceiver;
    const boundary = session.state === 'connected'
      && receiver?.status === 'known'
      && Number.isSafeInteger(generation)
      && generation === runtime.caps?.providerGeneration
      ? { providerGeneration: generation as number, receiver: receiver.receiver,
        controlSession: session.state, epoch: session.epoch } : null;
    const field = (name: PbtField) => {
      const path = `${receiver?.status === 'known' && receiver.receiver === 'SUB' ? 'sub' : 'main'}.${name}`;
      const status = state?.fieldStatus?.[path];
      const observedAt = status?.lastObservedMonotonic;
      const display = canonicalView?.filterPassband?.[name].display;
      const admitted = boundary !== null && status?.observed
        && typeof observedAt === 'number' && Number.isFinite(observedAt) && observedAt >= 0
        && observedAt > (typeof generation === 'number' && receiver?.status === 'known'
          ? pbtObservationFloors.get(pbtFloorKey(generation, receiver.receiver, name)) ?? -1 : -1);
      return admitted && (display?.state === 'current' || display?.state === 'stale')
        ? { status: display.state === 'current' ? 'fresh' as const : 'stale' as const,
          marker: { source: 'field' as const, value: observedAt } }
        : { status: 'unavailable' as const };
    };
    return { boundary, fields: { pbtInner: field('pbtInner'), pbtOuter: field('pbtOuter') } };
  };
  $effect(() => {
    const evidence = pbtEvidence();
    const retainedMatchesCanonical = (field: PbtField) => {
      const retained = untrack(() => pbtPresentation)[field];
      const incoming = evidence.fields[field];
      const current = canonicalView?.filterPassband?.[field];
      return retained !== null && incoming.status === 'fresh'
        && incoming.marker.source === retained.marker.source && incoming.marker.value === retained.marker.value
        && current?.display?.state === 'current' && current.display.value === retained.value;
    };
    const previous = retainedMatchesCanonical('pbtInner') || retainedMatchesCanonical('pbtOuter') ? {
      ...untrack(() => pbtPresentation),
      ...(retainedMatchesCanonical('pbtInner') ? { pbtInner: null } : {}),
      ...(retainedMatchesCanonical('pbtOuter') ? { pbtOuter: null } : {}),
    } : untrack(() => pbtPresentation);
    const pbtCanonical = canonicalView?.filterPassband && (
      evidence.fields.pbtInner.status !== 'fresh' || evidence.fields.pbtOuter.status !== 'fresh'
    ) ? {
      ...canonicalView,
      filterPassband: {
        ...canonicalView.filterPassband,
        ...(evidence.fields.pbtInner.status !== 'fresh' ? {
          pbtInner: {
            reading: { status: 'unknown' as const },
            availability: { ...canonicalView.filterPassband.pbtInner.availability, operational: false },
            display: evidence.fields.pbtInner.status === 'stale' ? canonicalView.filterPassband.pbtInner.display
              : { state: 'unknown' as const, reason: 'invalid-evidence' as const },
          },
        } : {}),
        ...(evidence.fields.pbtOuter.status !== 'fresh' ? {
          pbtOuter: {
            reading: { status: 'unknown' as const },
            availability: { ...canonicalView.filterPassband.pbtOuter.availability, operational: false },
            display: evidence.fields.pbtOuter.status === 'stale' ? canonicalView.filterPassband.pbtOuter.display
              : { state: 'unknown' as const, reason: 'invalid-evidence' as const },
          },
        } : {}),
      },
    } : canonicalView;
    const projected = pbtCanonical === null
      ? { state: EMPTY_PBT_PRESENTATION, view: null }
      : projectPbtPresentation(previous, pbtCanonical, evidence);
    pbtPresentation = projected.state;
    view = projected.view;
  });

  /**
   * MOR-1441 leg 2 — active receiver's wire index (0=MAIN, 1=SUB) for the
   * discrete-control pending accessors below, or `null` while unobserved.
   * Same conversion `tuneFrequency` below already uses.
   */
  let activeReceiverIndex: 0 | 1 | null = $derived(
    view?.activeReceiver.status === 'known'
      ? (view.activeReceiver.receiver === 'MAIN' ? 0 : 1)
      : null,
  );
  /**
   * MOR-1441 leg 2 — pending targets for `FilterSurface`/`DspSurface`/
   * `RfFrontEndSurface`, read off the command-bus lifecycle list like
   * `pendingFrequencyHz` below. Unlike that memoized `{MAIN?,SUB?}` object
   * (review B5), these are plain scalars — Svelte's own reactivity already
   * skips downstream work on an unchanged primitive, so no cache is needed
   * for the same effect. `null` while the active receiver is unobserved.
   */
  let pendingFilter = $derived(
    activeReceiverIndex === null ? null : getPendingFilterSelection(activeReceiverIndex),
  );
  let filterWidthFeedback = $derived(getFilterWidthControlFeedback());
  let ifShiftFeedback = $derived(getIfShiftControlFeedback(controlSession));
  let pbtInnerFeedback = $derived(getPbtInnerHzControlFeedback(controlSession));
  let pbtOuterFeedback = $derived(getPbtOuterHzControlFeedback(controlSession));
  let cwPitchFeedback = $derived(getCwPitchControlFeedback(controlSession));
  let keySpeedFeedback = $derived(getKeySpeedControlFeedback(controlSession));
  /**
   * Command feedback for every hosted DSP settings scalar. `nbLevel`,
   * `nbWidth` and AGC stay wire-raw; NR level, NB depth and the manual-notch
   * position (when the reading comes from the published domain) arrive already
   * in display units from the adapter (MOR-2635).
   */
  let dspScalarFeedback = $derived({
    nbLevel: getDspControlFeedback('nbLevel'),
    nbDepth: projectDspControlFeedbackToDisplay(
      'nbDepth', getDspControlFeedback('nbDepth'), runtime.caps,
    ),
    nbWidth: getDspControlFeedback('nbWidth'),
    nrLevel: projectDspControlFeedbackToDisplay(
      'nrLevel', getDspControlFeedback('nrLevel'), runtime.caps,
    ),
    notchFreq: getDspControlFeedback('notchFilter'),
    manualNotchWidth: getDspControlFeedback('manualNotchWidth'),
    agcTimeConstant: getDspControlFeedback('agcTimeConstant'),
  });
  let txAuxLevelFeedback = $derived.by<TxAuxLevelFeedback>(() => Object.fromEntries(
    TX_AUX_FEEDBACK_LEVELS.map(field => [
      field, getTxAuxControlFeedback(TX_AUX_FEEDBACK_FIELD[field], controlSession),
    ]),
  ) as unknown as TxAuxLevelFeedback);
  let dataModeArmed = $derived(getDataModeArmed());
  let pendingDataMode = $derived(dataModeArmed.armed ? dataModeArmed.value : null);
  // MOR-2907 F3: the Standard face's mode/AGC/attenuator armed facts — the
  // same ARMED-SIGNAL CONTRACT accessors the desktop-v2 panels (ModePanel/
  // AgcPanel/RfFrontEnd) consume, fed to the semantic hosts the same way
  // pendingDataMode above is. Display only: the confirmed reading stays the
  // sole selection source inside each host.
  let modeArmed = $derived(getModeArmed());
  let pendingMode = $derived(modeArmed.armed ? modeArmed.value : null);
  let agcArmed = $derived(getAgcArmed());
  let pendingAgcMode = $derived(agcArmed.armed ? agcArmed.value : null);
  let attArmed = $derived(getAttenuatorArmed());
  let pendingAtt = $derived(attArmed.armed ? attArmed.value : null);
  // MOR-1689: Filter Shape's own pending target (set_filter_shape), fed to
  // FilterInstrumentHost the same way pendingDataMode above is — the
  // desktop-v2 shape buttons live there, not in the settings-modal
  // FilterPanel.
  let filterShapeArmed = $derived(getFilterShapeArmed());
  let pendingFilterShape = $derived(filterShapeArmed.armed ? filterShapeArmed.value : null);
  // MOR-1689: the full shape command-feedback projection for the semantic
  // host's shared choice seam — consulted only while the shape control is
  // structural in the SAME view the host renders from, so a radio without
  // `filter_shape` never reads the lifecycle at all.
  let filterShapeFeedback = $derived(
    view?.filterPassband?.filterShapeControlStructural === true
      ? getFilterShapeControlFeedback() : undefined,
  );
  let modInputArmed = $derived(getModInputArmed());
  let pendingModInput = $derived(modInputArmed.armed ? modInputArmed.value : null);
  let pendingPreamp = $derived(
    activeReceiverIndex === null ? null : getPendingPreampLevel(activeReceiverIndex),
  );
  let rfSqlFeedback = $derived(getRfSqlControlFeedback(controlSession));
  let afLevelFeedback = $derived(runtime.rxEnabled
    ? undefined : getAfLevelControlFeedback(controlSession));
  let receiverAfLevelFeedback = $derived(runtime.rxEnabled || !canonicalView?.rxAudio?.receiverAfLevels
    ? undefined : {
      main: getAfLevelControlFeedback(controlSession, 'MAIN'),
      sub: getAfLevelControlFeedback(controlSession, 'SUB'),
    });
  let rfPowerFeedback = $derived(getRfPowerControlFeedback(controlSession));
  let rfFrontEndInstrumentPresentation = $derived({
    state: runtime.state,
    caps: runtime.caps,
    session: runtime.controlSession,
    view: canonicalView,
    controlModel: rfSqlControlModel,
    rfSqlFeedback,
  });
  let pendingNb = $derived(activeReceiverIndex === null ? null : getPendingNbOn(activeReceiverIndex));
  let pendingNr = $derived(activeReceiverIndex === null ? null : getPendingNrOn(activeReceiverIndex));
  /** MOR-2640: the NARROW pending target for the ACTIVE receiver — the
   *  same in-flight marker the DSP toggles read, display-only until the
   *  readback confirms. `null` while the active receiver is unobserved. */
  let pendingNarrow = $derived(
    activeReceiverIndex === null ? null : getPendingNarrow(activeReceiverIndex),
  );
  let pendingNotch = $derived(activeReceiverIndex === null ? null : getPendingNotchMode(activeReceiverIndex));
  let pendingNotchWidth = $derived(activeReceiverIndex === null ? null : getPendingManualNotchWidth(activeReceiverIndex));

  function requestKey(): void {
    if (runtime.pttStyle === 'momentary') return;
    tx.transmitOn();
  }
  /** Unconditional HTTP ForceOFF remains reachable in stale/faulted states. */
  function requestUnkey(): void {
    tx.forceOff();
  }

  /**
   * ATU TUNE emits a CARRIER — a transmit-causing action (MOR-1262 §2 slice 1
   * safety note i). Routing decision, recorded on MOR-1265: the *gate* is the
   * App-owned TX authority — the shared `keyBlockedReasons` predicate on the
   * LIVE snapshot, exactly what blocks the key intent — while the *carrier*
   * stays radio-owned (the ATU's own tune cycle, started by the backend
   * command). No TX lease is taken, so this never becomes a second key path
   * (safety note iii); it can only be more restrictive than keying, never
   * less. The snapshot is read HERE rather than from `txState` because the
   * transmitter can start between the last render and the click — the same
   * live-read discipline `requestUnkey` uses for the guard.
   */
  function requestAtuTune(): void {
    if (!view || keyBlockedReasons(view, tx.snapshot()).length > 0) return;
    txAuxIntents.onAtuTune();
  }

  /**
   * MOR-1322 (S3b) — per-digit tuning, routed to the SAME per-receiver
   * canonical VFO handlers the legacy VfoHeader used (`onMainFreqChange` /
   * `onSubFreqChange`), which own the optimistic patch and the `set_freq`
   * command. No new key path and no TX semantics (R9): this moves a frequency,
   * it never keys the transmitter.
   *
   * MOR-1425 review round 2 (B1 residual): this function funnels TWO
   * different gesture shapes into the same per-receiver VFO handlers —
   * `VfoSurface`'s per-digit wheel/arrow tuning below (a genuine RELATIVE
   * step, `kind` defaults to `'step'` so every existing digit-path call site
   * needs no change) and `enterFrequency`/`selectBand`'s bandless fallback
   * (both an ABSOLUTE typed/default target). `onMainFreqChange`/
   * `onSubFreqChange` themselves stay unconditional-`step()` (unchanged, so
   * every other caller — `RadioLayout`'s legacy `VfoHeader` wiring,
   * `MobileRadioLayout`'s `tuneBy` — is unaffected); an absolute source
   * routes around them entirely, through `vfo.onFreqChange`'s `'jump'` path
   * (review B1's original fix, already proven for spectrum click-to-tune /
   * EiBi / QSY recall), which clears any in-flight burst and emits the exact
   * target immediately, unpaced.
   */
  function tuneFrequency(
    receiver: 'MAIN' | 'SUB', frequencyHz: number, kind: 'jump' | 'step' = 'step',
  ): void {
    if (kind === 'jump') { vfo.onFreqChange(frequencyHz, receiver === 'MAIN' ? 0 : 1, 'jump'); return; }
    if (receiver === 'SUB') vfo.onSubFreqChange(frequencyHz);
    else vfo.onMainFreqChange(frequencyHz);
  }

  /**
   * MOR-1307 (vocabulary slice 7B) — band select and frequency entry, both
   * routed through the SHIPPED command vocabulary and both gated on a KNOWN
   * active receiver.
   *
   * The gate is the MOR-1322 B1 wrong-VFO dispatch class: `set_freq` /
   * `set_band` write the ACTIVE receiver's VFO, and the `band` facts are
   * themselves derived from the active receiver — so with `activeReceiver`
   * unobserved there is no honest target and neither intent may leave. The
   * surface disables the controls on the same condition; this is the second,
   * independent mechanism.
   *
   * A band WITHOUT a band-stacking register falls back to a plain frequency
   * set, and that fallback goes through `tuneFrequency` — the SAME per-receiver
   * path the VFO tuning uses — rather than `makeBandHandlers`' own fallback,
   * which hardcodes `receiver: 0` and would tune MAIN while SUB is active.
   * The BSR path stays the shipped handler untouched.
   */
  function selectBand(name: string): void {
    const state = runtime.state, caps = runtime.caps, session = runtime.controlSession;
    const model = toRadioViewModel(state, caps);
    const authority = bandFiniteAuthority(state, caps, session, model);
    const active = model?.activeReceiver;
    const choice = model?.band?.bandChoices.find(candidate => candidate.name === name);
    if (authority === null || active?.status !== 'known'
      || authority.activeReceiver !== active.receiver || choice === undefined) return;
    // MOR-1425 review round 2 (B1 residual): this bandless fallback is an
    // ABSOLUTE band default, not a step from the current frequency — 'jump'
    // so a hot digit-tuning burst on this receiver never absorbs it.
    if (choice.bsrCode !== null) band.onBandSelect(choice.name, choice.defaultHz, choice.bsrCode);
    else tuneFrequency(active.receiver, choice.defaultHz, 'jump');
  }
  function enterFrequency(frequencyHz: number): void {
    const state = runtime.state, caps = runtime.caps, session = runtime.controlSession;
    const model = toRadioViewModel(state, caps);
    const authority = bandFiniteAuthority(state, caps, session, model);
    const currentBand = model?.band;
    const capture = frequencyEntryCapture;
    if (capture !== null) {
      // Asked again at the moment of sending: a refused send keeps the dialog
      // open with its reason.
      frequencyEntrySendRefusal = frequencyEntryRefusal(capture);
      if (frequencyEntrySendRefusal !== null) return;
    }
    // MOR-6382: the gap gate — the SAME `isFrequencyTunable` check the entry
    // itself validates against, here as the second, independent mechanism
    // (MOR-1307 §(d)): a value inside the envelope but in no declared range
    // would otherwise reach `onDirectFrequencyChange`, which refuses it
    // silently (returns null, sends nothing).
    if (currentBand === undefined
      || currentBand.tuneMinHz === null || currentBand.tuneMaxHz === null
      || !Number.isFinite(frequencyHz)
      || frequencyHz < currentBand.tuneMinHz || frequencyHz > currentBand.tuneMaxHz
      || !isFrequencyTunable(frequencyHz, currentBand.tuneRanges)) return;
    if (capture !== null) {
      const slot = capture.target.slot;
      if ((slot.kind === 'slotted' || slot.kind === 'relative') && capture.expectedActiveSlot !== undefined) {
        const lifecycle = vfo.onDirectFrequencyChange({
          frequencyHz, receiver: capture.target.receiver, slot: slot.kind === 'relative' ? slot.role : slot.id,
          expectedActiveSlot: capture.expectedActiveSlot,
          providerGeneration: capture.providerGeneration, sessionEpoch: capture.sessionEpoch,
        });
        if (lifecycle === null) frequencyEntrySendRefusal = FREQUENCY_AUTHORITY_CHANGED;
        else frequencyEntryLifecycle = {
          id: lifecycle.id, epoch: lifecycle.originalEpoch,
        };
      } else {
        tuneFrequency(capture.target.receiver, frequencyHz, 'jump');
        frequencyEntryCapture = null;
        frequencyEntryLifecycle = null;
      }
      return;
    }
    const active = model?.activeReceiver;
    if (authority === null || active?.status !== 'known'
      || authority.activeReceiver !== active.receiver) return;
    // MOR-1425 review round 2 (B1 residual): a typed frequency is the most
    // explicitly ABSOLUTE gesture in the UI — 'jump', same reasoning as
    // `selectBand` above.
    tuneFrequency(active.receiver, frequencyHz, 'jump');
  }

  // MOR-7263: one wait for every A/B key on the page. Another connection or
  // another radio owes no answer to an earlier press.
  const vfoSelection = createVfoSelectionWait((receiver) =>
    selectedVfoLetter(view, receiver) ?? singleReadoutLetter(runtime.state, runtime.caps, receiver), () =>
    `${controlSession.epoch}:${runtime.caps?.providerGeneration}:${runtime.caps?.model}`, (receiver) =>
    getFieldStatus(runtime.state, `${receiver === 'SUB' ? 'sub' : 'main'}.activeSlot`)?.lastObservedMonotonic ?? null);
  function selectVfo(target: VfoSelection): void {
    vfo.onVfoSelect(target.receiver, target.slot.kind === 'slotted' ? target.slot.id : null);
  }
  function toggleDualWatch(): void {
    if (view?.dualWatch.status === 'known') vfo.onDualWatchToggle(!view.dualWatch.value);
  }
  /**
   * MOR-2509 bridge radio functions: the SAME handler facades the TX panel
   * keys use (`makeTxHandlers().onAtuToggle`, `makeVoxHandlers` composed in
   * `txAuxIntents.onVoxToggle`) and the SAME dial-lock intent the LCD
   * cockpits fire, so one function has one command path across both control
   * points. The dial lock flips the value the radio-wide fact already
   * carries; an unobserved leaf stays inert rather than guessing.
   */
  function toggleDialLock(): void {
    const lock = view?.radioWideIndicators?.dialLock.reading;
    if (lock?.status === 'known') systemIntents.onDialLock(!lock.value);
  }

  /**
   * MOR-2111 — the repeater panel's command seam. The confirmed facts are
   * read off the view model here; the dispatch is the handler singleton
   * (`getRepeaterHandlers`), and the pending markers come from the shared
   * command-lifecycle accessors (`getPendingRepeater*`).
   */
  const repeaterHandlers = getRepeaterHandlers();
  let ctcssTones = $derived(runtime.caps?.ctcssTones ?? []);

  function repeaterWireReceiver(receiver: ReceiverId): 0 | 1 {
    return receiver === 'SUB' ? 1 : 0;
  }

  function selectToneMode(receiver: ReceiverId, next: 'off' | 'tone' | 'tsql'): void {
    const group = view?.repeater?.[receiver === 'SUB' ? 'sub' : 'main'];
    const reading = group?.toneMode.reading;
    if (reading?.status !== 'known' || reading.value === next) return;
    repeaterHandlers.onToneModeChange(reading.value, next, repeaterWireReceiver(receiver));
  }

  function selectShift(receiver: ReceiverId, shift: RepeaterShift): void {
    repeaterHandlers.onShiftChange(shift, repeaterWireReceiver(receiver));
  }

  function stepToneFreqFor(receiver: ReceiverId, direction: 1 | -1): void {
    const group = view?.repeater?.[receiver === 'SUB' ? 'sub' : 'main'];
    const freq = group?.toneFreq.reading;
    const mode = group?.toneMode.reading;
    if (freq?.status !== 'known' || mode?.status !== 'known') return;
    const next = stepToneFreq(freq.value, ctcssTones, direction);
    if (next === freq.value) return;
    repeaterHandlers.onToneFreqChange(next, mode.value === 'tsql', repeaterWireReceiver(receiver));
  }

  function stepOffsetFor(receiver: ReceiverId, direction: 1 | -1): void {
    const group = view?.repeater?.[receiver === 'SUB' ? 'sub' : 'main'];
    const offset = group?.offsetHz.reading;
    if (offset?.status !== 'known') return;
    // MOR-3624 gate round 1: accumulate presses from the pending target
    // while its readback is still in flight, so two presses before the
    // radio answers step twice instead of dispatching the same value twice.
    const wire = repeaterWireReceiver(receiver);
    const base = getPendingRepeaterOffset(wire) ?? offset.value;
    const next = stepOffsetHz(base, direction);
    if (next === base) return;
    repeaterHandlers.onOffsetChange(next, wire);
  }

  function repeaterPendingFor(wire: 0 | 1): RepeaterPending {
    const shift = getPendingRepeaterShift(wire);
    return {
      toneMode: getPendingRepeaterTone(wire),
      shift: shift === null ? null : shiftFromDirection(shift),
      toneFreq: getPendingToneFreq(wire) !== null,
      offsetHz: getPendingRepeaterOffset(wire) !== null,
    };
  }
  let repeaterPending: Partial<Record<ReceiverId, RepeaterPending>> = $derived({
    MAIN: repeaterPendingFor(0), SUB: repeaterPendingFor(1),
  });

  const vfoOperationCallbacks = Object.freeze({
    onToggleSplit: vfo.onSplitToggle,
    onToggleDualWatch: toggleDualWatch,
    onSelectMainReceiver: vfo.onMainVfoClick,
    onSelectSubReceiver: vfo.onSubVfoClick,
    onEqualizeVfos: vfo.onEqual,
    onSwapVfos: vfo.onSwap,
  }) satisfies VfoOperationCallbacks;
  /** MOR-5872 — the capability tag of the radio's V/M switch, the one
   *  `memoryTagLeave()` and the `v` key's handler gate on. It alone decides
   *  whether the bridge draws the V/M key; the tuning source the radio
   *  reports then decides the key's state. */
  const TUNING_SOURCE_TAG = 'select_tuning_source';
  let hasTuningSource = $derived(runtime.caps?.capabilities.includes(TUNING_SOURCE_TAG) ?? false);
  let vfoOperationInput: VfoOperationProjectionInput | null = $derived(view === null ? null : {
    hasVfoPair: view.vfos.length > 1,
    hasDualReceiver,
    hasSplit: runtime.caps?.capabilities.includes('split') ?? false,
    hasDualWatch: runtime.caps?.capabilities.includes('dual_watch') ?? false,
    relativeIdentityUnknown: view.vfos.some((candidate) => candidate.slot.kind === 'relative'),
    activeReceiver: view.activeReceiver,
    split: view.split,
    dualWatch: view.dualWatch,
    actions: view.radioWideIndicators?.actions,
    radioFunctions: {
      tuner: view.radioWideIndicators?.atu,
      vox: view.txAux?.vox,
      dialLock: view.radioWideIndicators?.dialLock,
      vfoMemory: hasTuningSource ? vfoMemoryField(tuningSourceView(runtime.state)?.source) : undefined,
      onToggleTuner: txAuxIntents.onAtuToggle,
      onToggleVox: txAuxIntents.onVoxToggle,
      onToggleDialLock: toggleDialLock,
      onToggleVfoMemory: memoryHandlers.onToggleTuningSource,
    },
    callbacks: vfoOperationCallbacks,
    reasons: {
      receiverUnavailable: t('core.vfo.select.receiverUnavailableReason'),
      identityUnknown: t('core.vfo.ops.identityUnknownReason'),
      splitUnknown: t('core.vfo.split.unknownReason'),
      dualWatchUnknown: t('core.vfo.dualWatch.unknownReason'),
    },
  });

  // MOR-6666 — the LCD transmit bar renders this body in its own column.
  $effect(() => {
    deferredRxTx = deferRxTx ? deferredRxTxBody : undefined;
  });
</script>

<!-- MOR-6666: these two snippets sit at top level so the script block can
     hand the deferred body to the LCD transmit bar. -->
{#snippet rxTxSurface(standard = false)}
  {#if view}
    <RxTxSurface {view} tx={txState} {standard} hasTx={runtime.caps?.tx ?? null}
      momentary={runtime.pttStyle === 'momentary'} onPttDown={tx.pttOn} onPttUp={tx.pttOff}
      onRequestKey={requestKey} onRequestUnkey={requestUnkey} />
  {/if}
{/snippet}
<!--
  MOR-7188: the TX-adjacent notices live at top level beside `rxTxSurface`,
  so the script block's deferred body can carry them into the LCD transmit
  bar. Bodies are unchanged — moved, not copied — and still ungated on the
  view model, so they appear before the radio view has loaded.
-->
<!-- Server failure stays visible beside every RX/TX presentation. -->
{#snippet txFaultRecovery()}
  {#if txState.phase === 'failed' || txState.notice}
    <!-- MOR-4978 round 4: a drained TOT cut is a completed, clean release,
         not pending recovery — the recovery note must not claim otherwise
         once the state is settled back in RX. The narrow layout (which has
         no RX/TX fault line since MOR-2816) then shows the same operator
         sentence as the TX panel, through `faultMessage`.
         MOR-5433: the accepted-but-silent notice is likewise never
         pending recovery — it reads as its sentence from the moment it
         fires, whether the key is still held or already released.
         Round 2: the unknown-TX-state notice is the same class.
         Round 4: a notice never overrides the recovery warning — while
         the phase is 'failed' (a release still owed), the recovery line
         wins even when a preserved notice is also present. -->
    {@const settledCut = (txState.notice != null && txState.phase !== 'failed') || (isCompletedCutFault(txState.fault) && txState.radioTx === 'off' && txState.txRisk === 'none') || isNotTransmittingNotice(txState.fault) || isUnknownTxStateNotice(txState.fault)}
    <div class="tx-fault-recovery" data-testid="tx-fault-recovery" data-dismissable="false">
      {#if settledCut}
        <p class="tx-fault-note" data-testid="tx-fault-note" role="status">{faultMessage(txState)}</p>
      {:else}
        <p class="tx-fault-note" data-testid="tx-fault-reset-blocked" role="status">
          {t('core.rxTx.fault.recoveryPending')}
        </p>
      {/if}
    </div>
  {/if}
{/snippet}

<!--
  MOR-1258 (owner decision, 2026-08-04, gate item (b)). The conditional
  TX-adjacent alerts — the fault recovery above and the two
  ModInputTxWarning buttons ("Set LAN" / dismiss) — are formal members of
  the rx-tx zone: they render beside RxTxSurface (inside its bound zone
  element in the dual composition) rather than in a new `alerts` zone or
  as a pinned outside-by-design exception. Grouping them in one snippet
  keeps ONE place that decides where they render, mirroring `rxTxSurface`
  above.

  MOR-617 network-voice-TX preflight. It ships inside TxPanel, which this
  layout suppresses (`hideTxPanel`) — but this layout can now key network
  voice TX, and the controller's `start-audio` effect IS that path. Without
  the banner the operator keys with a mis-routed MOD input, no warning and
  no one-click "Set LAN" fix: the exact shape of the "web voice TX = noise"
  bug. Self-gating on `deriveModInputTxGuardProps().visible`, so the
  trigger conditions are byte-identical to the panel's, and — same as
  before MOR-1258 — NOT gated on the view model: it must warn even before
  capabilities load.
-->
{#snippet txAdjacentAlerts()}
  <!-- MOR-1245: one gate covers every render path (dual zone, single
       regions, single default, and the hostedChildren handoff), so a
       shell with its own fixed instance turns ALL of them off together. -->
  {#if !suppressModInputTxWarning}
    <ModInputTxWarning />
  {/if}
{/snippet}
<!--
  MOR-6666 — the deferred body the `deferRxTx` shell renders in its own
  column. It renders the snippets above, so the file still declares exactly
  one `<RxTxSurface>` tag and one mount; a saved workspace `zoneOrder` can
  reorder the surfaces that stay inline, but it cannot move this one back.
  MOR-7188: the TX-adjacent notices travel with the control — they render
  here beside it, not inline in the column, so exactly one visible instance
  of each exists.
-->
{#snippet deferredRxTxBody()}
  {@render rxTxSurface()}
  {@render txFaultRecovery()}
  {@render txAdjacentAlerts()}
{/snippet}

<div class="semantic-surfaces" class:hosted={hostedChildren !== undefined || externalPresentation !== null} data-testid="semantic-radio-surfaces">
  <!-- MOR-6204: the one Memory window dialog, outside every zone — every
       opener (zone button, sidebar panels, phone chip) reaches this same
       instance through the shared open state. -->
  <FrequencyEntryDialog
    open={isMemoryWindowOpen()}
    wide
    title={t('core.memory.open')}
    hideHeader
    onclose={closeMemoryWindow}
  >
    {#snippet children()}
      <MemoryWindow
        radio={memoryRadio}
        radioActions={controlSession.state === 'connected' ? getMemoryActionState() : undefined}
        radioKey={memoryRadioKey}
        local={{ onTune: tuneLocalChannel, modes: runtime.caps?.modes, tuneBlockedReason: localTuneBlockedReason }}
        rx={memoryRx}
        vfo={memoryVfo}
        lastCommandedSource={runtime.state?.lastCommandedSource}
        memoryTag={view?.memoryTag}
        onClose={closeMemoryWindow}
      />
    {/snippet}
  </FrequencyEntryDialog>
  <StationMeterInstrumentHost {subscribeStationMeterAuthority}>
  {#snippet children(stationMeters: StationMeterInstrumentHandles)}
  {#snippet receiverVfoOperations(appearance: ReceiverVfoAppearance)}
    {#if view}
      <VfoSurface
        viewModel={view}
        {receiveBandSegments}
        {appearance}
        showVfoList={false}
        operationInput={vfoOperationInput ?? undefined}
        groupLabel={t('core.vfo.radioWideGroupLabel')}
        {hasDualReceiver}
      />
    {/if}
  {/snippet}
  <ReceiverInstrumentHost
    subscribeControlAuthority={(handler) => runtime.subscribeControlAuthority((publication) =>
      handler({ ...publication, view: projectRadioView(publication.state, publication.caps, true) }))}
    {pendingFrequencyHz}
    onTuneFrequency={tuneFrequency}
    onFrequencyDigit={openFrequencyEntry}
    vfoOperations={receiverVfoOperations}
    frequencyRenderer={externalPresentation?.record.appearances.frequency}
    signalRenderer={externalPresentation?.record.appearances.meter.signal}
    presentationIsCurrent={externalPresentation?.isCurrent}
  >
  {#snippet children(receiverInstruments)}
  <RxAudioInstrumentHost
    presentation={rxAudioInstrumentPresentation}
    subscribeControlAuthority={(handler) => runtime.subscribeControlAuthority((publication) =>
      handler({ ...publication, view: projectRadioView(publication.state, publication.caps, true) }))}
    onAfLevelChange={rxAudioIntents.onAfLevelChange}
    afLevelFeedback={afLevelFeedback}
    onReceiverAfLevelChange={rxAudioIntents.onReceiverAfLevelChange}
    {receiverAfLevelFeedback}
    onMonitorModeChange={(mode) => rxAudioIntents.onMonitorModeChange(mode)}
    onFocusChange={(focus) => routingIntents.onFocusChange(focus)}
    onSplitStereoChange={(split) => routingIntents.onSplitStereoChange(split)}
    routingGains={rxAudioRoutingGains}
    onChannelGainChange={(channel, value) => routingIntents.onChannelGainChange(channel, value)}
    onModInputChange={semanticHandlers.mode.onModInputChange}
    onSetModInputLan={setModInputLan}
    {...rxAudioFiniteRendererSelection}
  >
  {#snippet children(rxAudioInstruments)}
  <RfFrontEndInstrumentHost
    presentation={rfFrontEndInstrumentPresentation}
    subscribeControlAuthority={(handler) => runtime.subscribeControlAuthority((publication) =>
      handler({ ...publication, view: projectRadioView(publication.state, publication.caps, true) }))}
    onLevelChange={(field, value) => RF_FRONT_END_LEVEL_INTENT[field](value)}
    {pendingPreamp}
    {pendingAtt}
    onPreChange={(level) => rfFrontEndIntents.onPreChange(level)}
    onAttChange={(db) => rfFrontEndIntents.onAttChange(db)}
    onDigiSelToggle={rfFrontEndIntents.onDigiSelToggle}
    onIpPlusToggle={rfFrontEndIntents.onIpPlusToggle}
    {...rfFrontEndFiniteRendererSelection}
  >
  {#snippet children(rfFrontEndInstruments)}
  {#snippet vfoInstrumentComposition(vfoOperations: VfoOperationHandles)}
  <FilterInstrumentHost
    {...filterFiniteRendererSelection} {view} {pendingFilter} {pendingMode} {pendingFilterShape} {pendingDataMode} {pendingModInput}
    {filterShapeFeedback}
    onModeChange={filterIntents.onModeChange}
    onFilterChange={filterIntents.onFilterChange}
    onFilterShapeChange={filterIntents.onFilterShapeChange}
    onDataModeChange={filterIntents.onDataModeChange}
    onModInputChange={filterIntents.onModInputChange}
  >
  {#snippet children(filterInstruments)}
  <BandInstrumentHost
    {...bandFiniteRendererSelection} {view} entryRendererContext={bandFiniteRendererContext}
    onSelectBand={selectBand} onEnterFrequency={enterFrequency}
    frequencyEntryEnabled={frequencyEntryCapture === null || frequencyEntrySubmitEnabled}
    frequencyEntryUnavailableReason={frequencyEntryBlock ?? undefined}
    showPermitCaption={bandPermitCaption}
  >
  {#snippet children(bandInstruments)}
  <FrequencyEntryDialog
    open={frequencyEntryCapture !== null}
    targetLabel={frequencyEntryCapture
      ? `${frequencyEntryCapture.target.receiver}${frequencyEntryCapture.target.slot.kind === 'slotted'
        ? ` VFO ${frequencyEntryCapture.target.slot.id}`
        : frequencyEntryCapture.target.slot.kind === 'relative'
          ? ` ${frequencyEntryCapture.target.slot.role} VFO` : ''}` : ''}
    returnFocus={frequencyEntryCapture?.trigger}
    initialText={frequencyEntryCapture?.typedDigit}
    status={frequencyEntryStatus}
    onclose={() => {
      bandInstruments.cancelFrequencyEntry();
      frequencyEntryCapture = null;
      frequencyEntryLifecycle = null;
    }}
  >
    {#snippet children()}{@render bandInstruments.frequencyEntry()}{/snippet}
  </FrequencyEntryDialog>
  <AntennaInstrumentHost
    {view} tx={txState} readTx={() => tx.snapshot()}
    subscribeControlAuthority={(handler) => runtime.subscribeControlAuthority((publication) =>
      handler({ ...publication, view: projectRadioView(publication.state, publication.caps, true) }))}
    onSelectPort={(port) => ANTENNA_PORT_INTENT[port]?.()}
    onToggleRxAnt={antennaIntents.onToggleRxAnt}
    finiteAppearance={selectedFiniteAppearance}
  >
  {#snippet children(antennaInstruments, antennaLayout)}
  <CwKeyerInstrumentHost
    {view} {keySpeedFeedback} pitchFeedback={cwPitchFeedback}
    onLevelChange={(field, value) => CW_LEVEL_INTENT[field](value)}
    scalarAppearance={externalPresentation?.record.appearances.scalar}
    presentationIsCurrent={externalPresentation?.isCurrent}
  >
  {#snippet children(cwKeyerInstruments)}
  <DspInstrumentHost
    {...dspFiniteRendererSelection} {view} {agcLabels} {pendingNb} {pendingNr} {pendingNotch} {pendingAgcMode}
    onToggle={(field, next) => DSP_TOGGLE_INTENT[field](next)}
    onNotchModeChange={dspIntents.onNotchModeChange}
    onAgcModeChange={agcIntents.onAgcModeChange}
    settingsPanel={standardDspSettings}
    onOpenSettings={(panel) => standardDspSettings = panel}
  >
  {#snippet children(dspInstruments)}
  <DspScalarHost
    {view} feedback={dspScalarFeedback} {nbLevelMax} {nbLevelPercent} {notchWidthChoices} {pendingNotchWidth}
    onLevelChange={(field, value) => DSP_LEVEL_INTENT[field](value)}
    scalarAppearance={externalPresentation?.record.appearances.scalar}
    presentationIsCurrent={externalPresentation?.isCurrent}
  >
  {#snippet children(dspScalars)}
  <RitXitScanInstrumentHost
    {...ritXitFiniteRendererSelection} {view}
    onRitToggle={ritXitIntents.onRitToggle}
    onXitToggle={ritXitIntents.onXitToggle}
    onClear={ritXitIntents.onClear}
  >
  {#snippet children(ritXitInstruments)}
  {#if readonlyDisplay}
    {#if view}{@render readonlyDisplay(view,
      (managedScope && !scopeDemanded) || (!scopeAuthority && runtime.caps?.vfoReadback !== 'none') ? null : scopeStream,
      audioScopeStream)}{/if}
  {:else}
  {#if view}
    {#if strips === 'dual'}
      <div class="channel-strips" data-testid="channel-strips">
        {#each renderedStrips(view) as { key, receiverId, zoneId, slotPosition, sliced, active, groupLabel } (key)}
          <!--
            `data-zone-id`: the first strip is `primary-vfo` and every later
            one `secondary-vfo`.
            `data-strip-slot` is emitted on the `slot` path only: on the
            `receiver` path `slotPosition` is undefined and the attribute is
            absent, which is what keeps the shipped decks unchanged.
          -->
          {@const operational = isOperationalStrip(view, receiverId)}
          <div
            class="channel-strip"
            data-testid={`channel-strip-${key}`}
            data-zone-id={zoneId}
            data-strip-receiver={receiverId}
            data-strip-slot={slotPosition}
            data-strip-active={active}
            data-strip-operational={operational}
          >
            {#if !operational}
              <p class="strip-unavailable" data-strip-unavailable-reason>
                {t('core.vfo.select.receiverUnavailableReason')}
              </p>
            {/if}
            <!--
              `selectionPoolSize`: the slice below holds this receiver's VFOs
              only, but the operator can still choose across the WHOLE radio —
              without the pool the MOR-977 gate reads a 1-VFO slice as
              "structurally nothing to choose" and an `ab_shared` cockpit
              silently loses its only receiver-selection control.
              `showRadioWideFacts={false}`: split / dual-watch / active-receiver
              are radio-wide and now live in the global zone below (MOR-1068);
              a strip owns nothing but its own receiver.
              `groupLabel`: without it all three mounted surfaces share one
              generic accessible name and assistive tech cannot tell the
              strips apart. On the `slot` path two columns can share one
              receiver, so the one carrying no receiver instruments is named
              by its own VFO position instead (`slotGroupLabel`).
              `suppressIdentitySelectors` (T207, STOPGAP): the A/B identity
              selectors resolve which COLUMN is A and which is B — a relation
              between the two, not a fact of either — so the slot path
              withholds them until that relation has a surface of its own
              (T183).
              `disabled` (MOR-1256): a structurally-dual, operationally-
              degraded receiver (`dual-rx-unavailable`) keeps its strip
              PRESENT but forces its select controls inert — the shared
              RxTxSurface below is untouched, so single TX authority stays
              radio-wide regardless of which strip this gates.
            -->
            <VfoSurface
              viewModel={sliced}
              {receiveBandSegments}
              selectionPoolSize={view.vfos.length}
              showRadioWideFacts={false}
              {groupLabel}
              onSelectVfo={selectVfo}
              onTuneFrequency={tuneFrequency}
              onOpenFrequencyEntry={frequencyEntrySupported ? openFrequencyEntry : undefined}
              onFrequencyDigit={openFrequencyEntry}
              disabled={!operational}
              indicatorReceiver={receiverId}
              suppressIdentitySelectors={stripBy === 'slot'}
              abSelectionOnReadout={singleReadoutAbSelection(runtime.caps)}
              slotSelectable={vfoSlotSelectable(runtime.caps)}
              {vfoSelection}
              frontPanelVfoChangeUnreported={runtime.caps?.frontPanelVfoChangeUnreported === true}
              {receiverInstruments}
              continuitySession={meterContinuitySession}
              {pendingFrequencyHz}
            />
          </div>
        {/each}
      </div>
      <!--
        The radio-wide row, rendered ONCE and outside every strip. It used to
        ride in the first strip's column, which put "Active receiver: SUB"
        inside the column without the active border (MOR-1067 verification
        #4). Binding it to the ACTIVE strip instead is proven worse — a
        verifier mutant made split/dual-watch vanish whenever `activeReceiver`
        was unobserved. It is not `aria-disabled`: it holds live switches that
        already gate themselves on their own observed facts (F7).
      -->
      {#if zoneShows('global', 'vfo')}
        <div class="cockpit-global-row" data-testid="cockpit-zone-global" data-zone-id="global">
          <!--
            MOR-1321: the VFO ops ride with the radio-wide facts, so in the dual
            composition they land HERE — once, in the global row — and not in the
            per-receiver strips above, which set `showRadioWideFacts={false}`.
            Same placement rule split/dual-watch already follow, for the same
            reason: one radio-wide action must not appear once per receiver.
          -->
          {@render receiverInstruments.vfoOperations(vfoAppearance)}
        </div>
      {/if}
    {/if}
  {/if}

  <!--
    MOR-1082: the single composition's VFO half, moved into a snippet for the
    same reason `rxTxSurface` is one — so the two surfaces the layout's single
    zone mounts can be rendered in the ORDER that zone resolves to, from one
    place, with exactly one `<VfoSurface>` tag per composition. Its render
    site below is where the default path's VFO already was, so an unresolved
    or default plan reproduces today's element sequence exactly.
  -->
  {#snippet vfoSurface(
    appearance: InstrumentVfoAppearance = vfoAppearance, operationControls?: Snippet<[vfoMemory: Snippet | undefined]>,
  )}
    {#if view}
      {@const mountedView = view}
      <VfoSurface
        viewModel={mountedView}
        {receiveBandSegments}
        {appearance}
        {vfoTiles}
        operationInput={vfoOperationInput ?? undefined}
        {operationControls}
        onSelectVfo={selectVfo}
        abSelectionOnReadout={singleReadoutAbSelection(runtime.caps)}
        slotSelectable={vfoSlotSelectable(runtime.caps)}
        {vfoSelection}
        onTuneFrequency={tuneFrequency}
        frontPanelVfoChangeUnreported={runtime.caps?.frontPanelVfoChangeUnreported === true}
        onOpenFrequencyEntry={frequencyEntrySupported ? openFrequencyEntry : undefined}
        onFrequencyDigit={openFrequencyEntry}
        {hasDualReceiver}
        {receiverInstruments}
        continuitySession={meterContinuitySession}
        {pendingFrequencyHz}
        disabledForReceiver={(receiver) => !isOperationalStrip(mountedView, receiver)}
      />
    {/if}
  {/snippet}
  <!--
    MOR-1069 (finding N1, routed from the MOR-1068 verification). The
    wrapper used to render on EVERY path as an inert `display: contents`
    naming shell, which left the single/default path no longer
    element-identical to its pre-cockpit shape. It is now rendered ONLY in
    the dual composition, where it is a real, bound zone element the
    cockpit's responsive rules can place — an inert wrapper cannot be a
    grid/flex item, so "leave it inert" was not an option once the zone had
    to move between arrangements. `__tests__/semantic-rx-tx-wiring.component.test.ts`
    re-pins that bare shape under NO_PLAN: it supplies no surface plan, so
    `zoneOwning()` is null and the surface renders bare there whatever
    `regions` says. Standard and SDR now request declared region hosts;
    other single compositions retain the existing bare VFO/TX path.

    The `rxTxSurface` snippet (declared above the markup) is deliberate: it keeps exactly ONE `<RxTxSurface>` tag in
    this file, so single TX authority stays a property of the SOURCE rather
    than of which branch happens to be taken. Pinned as such by
    `presentation/layouts/__tests__/cockpit-responsive-composition.test.ts`.
    MOR-1258 moves the invocation below out from under the outer
    `{#if view}` (the rx-tx zone and the TX-adjacent alerts it now carries
    must exist even while `view` is still null — see the alerts comment
    below), so the view-model gate now lives on the snippet itself.
  -->
  <!-- MOR-7188: `txFaultRecovery` and `txAdjacentAlerts` live at top level
       beside `rxTxSurface` now (see above the markup), so the deferred bar
       body can carry them; every `{@render}` below reaches those same
       snippets. -->

  <!--
    MOR-1265. STRUCTURAL gate: the surface mounts only when the view model
    actually carries the group, so a radio the MOR-1244 evidence gate
    declined renders the pre-1265 element shape exactly (pinned in
    `__tests__/semantic-tx-aux-wiring.component.test.ts`).

    The generic `zoned()` path owns placement. In the ordered SDR branch, a
    resolved plan can subtract both the `tx-aux` host and body; a no-plan mount
    keeps the available surface bare. `view?.txAux` keeps the surface absent
    while the view is null.
  -->
  <!--
    MOR-1336 — the ONE zone-aware mount path, applied uniformly to every
    optional surface that used to render bare. Declared → a real zone element
    the layout's arrangement can place; undeclared → bare by default, exactly
    as before — unless the caller passes `allowBare={false}` (MOR-2150 below).

    `vfo`/`rxTx` reach it only through the single composition's `regions`
    branch (MOR-2231), and only for the WRAPPER. Their bodies stay bespoke
    snippets — per-receiver slicing, the `showVfoList`/`showRadioWideFacts`
    split and the R6 TX-adjacent alerts are arrangements no uniform wrapper can
    express, which is why the DUAL composition still builds its own
    `.rx-tx-zone` rather than calling this.

    `present` is the surface's OWN structural gate, hoisted to the wrap
    decision. Without it a declared zone would render as an empty `<div>` for a
    radio whose view model carries no such group — an "empty promise" zone,
    exactly what MOR-1069 forbids. The snippet bodies keep their own `{#if}`
    as well: one decides whether the zone exists, the other whether the surface
    does, and they must agree.

    MOR-2150 — `allowBare` (default `true`, unchanged for every call site that
    existed before this ticket). The DUAL composition's MOR-1069 rule is
    stricter than the single composition's: no focusable control may sit
    outside a declared zone, with `rx-tx` last in tab order, so "no zone →
    bare" is not a safe fallback there for a control-bearing surface the way
    it is in `single`. Passing `false` turns "no zone → bare" into "no zone →
    nothing", still through this one path and the same `zoneOwning()` lookup —
    not a second mount mechanism, a different answer to "and if nobody owns
    it?".
  -->
  {#snippet presented(surface: SemanticSurfaceName, body: Snippet, chrome?: PanelChrome)}
    {#if vfoAppearance === 'semantic' && hostedChildren === undefined}{@render body()}
    {:else}<SemanticControlPanel {surface} {...chrome}>{@render body()}</SemanticControlPanel>{/if}
  {/snippet}

  {#snippet zoned(
    surface: SemanticSurfaceName, present: boolean, body: Snippet, allowBare = true,
    chrome?: PanelChrome, frame = true,
  )}
    {#if present}
      {@const zoneId = zoneOwning(surface)}
      {#if zoneId !== null}
        <div class="surface-zone" data-zone-id={zoneId}>{#if frame}{@render presented(surface, body, chrome)}{:else}{@render body()}{/if}</div>
      {:else if allowBare}{#if frame}{@render presented(surface, body, chrome)}{:else}{@render body()}{/if}{/if}
    {/if}
  {/snippet}

  {#snippet txAuxSurface(
    finiteHandles: TxAuxFiniteHandles, scalarHandles: TxAuxScalarHandles,
    showFinite = true, showScalars = true,
  )}
    {#if view?.txAux}
      <TxAuxSurface {view} tx={txState} {finiteHandles} {scalarHandles} {showFinite} {showScalars} />
    {/if}
  {/snippet}

  <!--
    MOR-1273 (vocabulary slice 2B). Same structural gate, same reasoning as
    `txAuxSurface` above: the surface mounts only when the view model actually
    carries the MOR-1269 `meters` group, so a radio that reports no meters —
    or one for which no App TX authority was supplied, and therefore no honest
    TX relevance could be stated — renders the pre-1273 element shape exactly.
    CORRECTION: `'meters'` became DECLARABLE with this slice, and MOR-1341
    (S5) declared it — `desktop-declarations.ts` carries `{ id: 'meters',
    surfaces: ['meters'] }`, and `RadioLayout.svelte` retires the legacy
    `<MetersDockPanel>` on that declaration. The "bare and unzoned in BOTH
    compositions" shape this paragraph described held only until S5. It still
    renders bare in the DUAL composition, whose only layout
    (`dual-receiver-cockpit.ts`) declares no `meters` zone. The zone schema
    stays config-free (risk R3) either way.

    It takes no intent callbacks. The persistent station host above every
    replaceable body owns the authority subscription and motion; this slot only
    places its passive handles. TX truth is still decided by the adapter from
    the App-owned authority, and the surface remains a readout.
  -->
  {#snippet metersSurface()}
    {#if view?.meters}
      <MetersSurface handles={stationMeters} />
    {/if}
  {/snippet}

  <!--
    MOR-1279 (vocabulary slice 3B). Same structural gate and same reasoning as
    `txAuxSurface`/`metersSurface` above: the surface mounts only when the view
    model actually carries the MOR-1274 `rxAudio` group, so a radio with no
    audio chain renders the pre-1279 element shape exactly.

    UNLIKE those two, it is control-bearing — the first semantic surface with
    interactive controls the DUAL composition's only layout
    (`dual-receiver-cockpit.ts`) declares no zone for — and the cockpit has a
    hard MOR-1069 rule: every focusable control lives inside a declared zone,
    and the rx-tx zone is LAST in the tab order. A control-bearing surface
    mounted bare would break both clauses at once, and the two alternatives
    are worse — binding a zone id no layout asked for is the MOR-1069 lesson
    itself, and folding the controls into the rx-tx zone would put an AF
    slider between the operator and the unkey button. MOR-2150 closes the
    third option — `allowBare={false}` below — so it mounts through `zoned()`
    in BOTH compositions, same as `txAux`/`meters`, and dual just never falls
    back to bare. `'rxAudio'` became DECLARABLE with this slice, so the
    cockpit gains the surface the moment its manifest declares a zone for it —
    a layout decision, separately reviewed, exactly as txAux and meters left
    it. `desktop-v2` HAS since made that decision (MOR-1368, S9), which is why
    the single composition mounts this surface zoned UNDER THAT LAYOUT — not
    under `sdr-test`/`mobile`/`lcd-*`, which declare no such zone. The cockpit
    has made no such decision either, so it still renders nothing there.

    The surface takes no authority snapshot and no intent callbacks (MOR-2425
    RX-B/RX-C): `RxAudioInstrumentHost` above is now the sole owner of all
    five finite handles AND their command wiring, the same shape
    `RfFrontEndInstrumentHost`/`DspInstrumentHost` already established — this
    snippet only decides WHERE the grouped surface (or, on `desktop-v2`, the
    named Standard seats via `finiteLayout`) is placed.
  -->
  {#snippet rxAudioSurface(finiteLayout?: RxAudioFiniteLayout)}
    {#if view?.rxAudio}
      <RxAudioSurface {view} handles={rxAudioInstruments} {finiteLayout} />
    {/if}
  {/snippet}

  <!--
    MOR-1304 (vocabulary slice 4B). Same structural gate as `metersSurface`
    above: the surface mounts only when the view model carries EITHER of the
    two fact groups it renders (`view.modeFilter` from MOR-1280, `view.
    filterPassband` from MOR-1284) — a radio the evidence gate declined on
    both renders the pre-1304 element shape exactly.

    UNLIKE `txAuxSurface`/`metersSurface` it is control-bearing (fix round,
    verify-MOR-1304 F1). `FilterSurface` renders focusable controls, and the
    DUAL COCKPIT manifest (`dual-receiver-cockpit.ts`) declares no `filter`
    zone, so a bare mount there would put every one of those controls outside
    every declared zone and after the `rx-tx` zone that MOR-1069 requires to
    end the tab order — exactly the shape the MOR-1279/MOR-1336 zone-mount
    ruling forbids for any control-bearing surface. MOR-2150 (`allowBare=
    false` below) closes that off structurally rather than by convention:
    dual never falls back to bare, so `'filter'` mounts there the moment
    whichever layout's manifest declares a zone for it — a layout decision,
    separately reviewed, exactly as rxAudio left it.

    CORRECTION (MOR-1494 review round): the SINGLE composition (`desktop-v2`)
    already made that layout decision — `desktop-declarations.ts:71` declares
    `{ id: 'filter', surfaces: ['filter'] }` (landed with MOR-1366, S7). Since
    then `FilterSurface`, not `LeftSidebar`'s legacy `FilterPanel`, has been
    the LIVE renderer on `desktop-v2` (`RadioLayout.svelte`'s
    `!declared.has('filter')` suppression). This paragraph previously read as
    if no manifest anywhere had declared the zone yet; it hadn't been updated
    after S7 landed, and that staleness led a later review round to
    misdiagnose which component renders the IF-shift control on desktop-v2.
    The dual cockpit remains the one manifest still undeclared for this zone
    (`sdr-test`, `mobile` and the two `lcd-*` layouts declare no `filter` zone
    either), so it still renders nothing there.
  -->
  {#snippet filterSurface(finiteLayout?: FilterFiniteLayout)}
    {#if view?.modeFilter || view?.filterPassband}
      <FilterSurface
        {view} handles={filterInstruments} {finiteLayout}
        {filterWidthFeedback} {ifShiftFeedback} {pbtInnerFeedback} {pbtOuterFeedback}
        onFilterWidthChange={filterIntents.onFilterWidthChange}
        onWidthReset={filterWidthRadioDefault ? filterIntents.onFilterWidthReset : undefined}
        onIfShiftChange={filterIntents.onIfShiftChange}
        onPbtInnerChange={filterIntents.onPbtInnerChange}
        onPbtOuterChange={filterIntents.onPbtOuterChange}
        onPbtReset={filterIntents.onPbtReset}
        onNarrowToggle={filterIntents.onNarrowToggle}
        {pendingNarrow}
      />
    {/if}
  {/snippet}

  <!--
    MOR-1309 (vocabulary slice 8C, SAFETY-ADJACENT). Same structural gate as
    the surfaces above, and the SAME control-bearing status `rxAudio` carries:
    this surface renders focusable controls and the DUAL composition's only
    layout (`dual-receiver-cockpit.ts`) declares no `antenna` zone. MOR-2150
    passes `allowBare={false}` below for exactly this reason: a plain
    `zoned()` call would grant nothing (`zoneOwning()` returns null for a
    surface the ACTIVE layout has not declared, and the default renders
    bare — the violating shape MOR-1069 forbids); `allowBare={false}` makes
    the mount render nothing instead. Its absence from the dual composition
    is pinned by name in `__tests__/semantic-antenna-wiring.component.test.ts`.
    `'antenna'` became DECLARABLE with this slice, and `desktop-v2` declared
    it in MOR-1367 (S8) — which is why the SINGLE composition mounts it zoned
    under THAT layout (not under `sdr-test`/`mobile`/`lcd-*`). The cockpit has
    made no such decision, so it still renders nothing there.

    It DOES take the App-owned TX authority snapshot: unlike `rxAudio`,
    switching a TX antenna under power is a hazard, and the surface gates on
    the SHARED `keyBlockedReasons` predicate applied to this snapshot. It
    still takes no lease and keys nothing — exactly one `<RxTxSurface>`
    remains the key/unkey authority (R9).
  -->
  {#snippet antennaSurface(controlLayout?: Snippet)}
    {#if controlLayout}
      {#if view?.antenna || runtime.caps?.antennas === 1}
        {@render controlLayout()}
      {/if}
    {:else if view?.antenna}
      <AntennaSurface
        {view} tx={txState} handles={antennaInstruments} layout={antennaLayout}
      />
    {/if}
  {/snippet}

  <!--
    MOR-1305 (vocabulary slice 5B). Same structural gate and same reasoning as
    `rxAudioSurface` above: the surface mounts only when the view model
    actually carries the MOR-1290 `dsp` group, so a radio the evidence gate
    declined renders the pre-1305 element shape exactly.

    Like `rxAudioSurface` and UNLIKE `txAuxSurface`/`metersSurface`, it is
    control-bearing (MOR-1304/MOR-1305 zone-mount ruling). `DspSurface`
    renders focusable range and choice controls, and `desktop-v2` declared a
    `dsp` zone in MOR-1368 (S9) while the cockpit still declares none; the
    cockpit's MOR-1069 rule forbids mounting any control-bearing surface bare
    in the dual composition: every focusable control must live inside a
    declared zone, with rx-tx last in the tab order — which is exactly why
    MOR-2150 mounts it there with `allowBare={false}` below rather than the
    default. `'dsp'` became DECLARABLE with this slice, so the cockpit gains
    the surface the moment its manifest declares a zone for it — a layout
    decision, separately reviewed, exactly as rxAudio left it. It still
    renders nothing there today.

    `agcLabels`/`nbLevelMax`/`nbLevelPercent` are the caps-echo metadata
    carry-forward (1) requires stay OUT of the view model — read at this seam,
    from `runtime.caps`, and handed to the two persistent DSP hosts as plain
    props (`agcLabels` to the finite host, the two `nbLevel*` to the scalar
    host), never to this surface.
  -->
  {#snippet dspSurface(
    finiteLayout?: DspFiniteLayout, scalarLayout?: DspScalarLayout, part: DspSurfacePart = 'all',
    compactAgcTime = false,
  )}
    {#if view?.dsp}
      <DspSurface
        {view} finiteHandles={dspInstruments} {finiteLayout}
        scalarHandles={dspScalars} {scalarLayout} {part} {compactAgcTime} {notchWidthChoices} {pendingNotchWidth}
        settingsPanel={compactAgcTime ? standardDspSettings : null}
        onSettingsPanelChange={(panel) => standardDspSettings = panel}
        onLevelChange={(field, value) => DSP_LEVEL_INTENT[field](value)}
      />
    {/if}
  {/snippet}
  {#snippet groupedDspSurface()}{@render dspSurface()}{/snippet}

  <!--
    MOR-1306 (vocabulary slice 6B). The grouped surface uses the same
    structural gate as `rxAudioSurface` above: it mounts only when the view
    model carries the MOR-1292/MOR-1293 `rfFrontEnd` group. The hosted Standard
    path below has one explicit extension: a supplied finite layout may carry
    structurally available AGC even when the RF group itself is absent.

    CONTROL-BEARING — the MOR-1304 mounting canon (`RfFrontEndSurface.svelte`'s
    file header): this surface carries focusable controls (preamp and
    attenuator choice buttons, RF-gain/squelch sliders, DIGI-SEL/IP+ toggles)
    and the DUAL composition's only layout (`dual-receiver-cockpit.ts`)
    declares no `rfFrontEnd` zone, so a bare dual mount would put controls
    outside every declared zone — exactly the defect the MOR-1279 rxAudio
    precedent avoided, and exactly why MOR-2150 mounts it with
    `allowBare={false}` below. `'rfFrontEnd'` became DECLARABLE with this
    slice, and `desktop-v2` declared it in MOR-1366 (S7); the cockpit gains
    the surface the moment a rework slice declares a zone for it there, same
    as `rxAudio` left it — it still renders nothing there today.
  -->
  {#snippet rfFrontEndSurface(finiteLayout?: RfFrontEndFiniteLayout)}
    {#if view && (view.rfFrontEnd || finiteLayout)}
      <RfFrontEndSurface {view} levelHandles={rfFrontEndInstruments} {finiteLayout} />
    {/if}
  {/snippet}

  <!--
    MOR-1307 (vocabulary slice 7B). Same structural gate as the surfaces above,
    and the SAME control-bearing status as `rxAudioSurface`, for the same
    MOR-1069 reason: this surface is control-bearing (band buttons, a
    frequency entry field and its Set button) and the DUAL composition's only
    layout (`dual-receiver-cockpit.ts`) declares no `band` zone, so a bare
    dual mount would put focusable controls outside every declared zone and
    break the cockpit's "tab order ends in rx-tx" invariant. A plain `zoned()`
    call does not prevent that by itself — `zoneOwning()` answers `null` for a
    surface the ACTIVE layout has not declared, and the default renders BARE,
    which is the violating shape — so MOR-2150 passes `allowBare={false}`
    below instead. `'band'` becomes DECLARABLE with this slice, and
    `desktop-v2` declared it in MOR-1367 (S8) — retiring `BandSelector`'s HAM
    half only, through `hamBands={!declared.has('band')}`. The cockpit gains
    the surface the moment a rework slice declares a zone for it there, and
    the dual absence is pinned by name in
    `__tests__/semantic-band-wiring.component.test.ts`.

    Its finite renderer context follows the shared synchronous control-authority
    publication. The invoke path below independently re-reads that authority
    before resolving the named choice and receiver.
  -->
  {#snippet bandSurface(controlLayout?: BandControlLayout)}
    {#if view?.band}
      <BandSurface {view} handles={bandInstruments} {controlLayout} />
    {/if}
  {/snippet}

  <!-- MOR-7263: the A and B keys of the receiver that has a VFO pair. They
       choose the VFO in use, never the active receiver or the TX target. -->
  {#snippet mainVfoSelect()}
    {#if view}
      <VfoSelectKeys
        selected={vfoSelection.selected('MAIN')}
        disabled={!isOperationalStrip(view, 'MAIN')}
        waiting={vfoSelection.waiting('MAIN')}
        linkReason={runtime.caps?.frontPanelVfoChangeUnreported === true
          ? t('core.vfo.link.vfoChangeUnreported') : undefined}
        onSelect={(id) => vfoSelection.request('MAIN', id, () =>
          selectVfo({ receiver: 'MAIN', slot: { kind: 'slotted', id } }))}
      />
    {/if}
  {/snippet}

  <!-- MOR-7260: each placement is its own copy; the open tab is per copy. -->
  {#snippet bandTabs()}
    <BandSelector
      semanticHamBands={bandInstruments.bandChoice}
      receiverKnown={view?.activeReceiver.status === 'known'}
    />
  {/snippet}

  <!--
    MOR-1308 (vocabulary slice 8B). Same reasoning as `rxAudioSurface` above:
    the second semantic surface carrying interactive controls the DUAL
    composition's only layout (`dual-receiver-cockpit.ts`) declares no zone
    for, so — per the MOR-1304 mounting canon — MOR-2150 mounts it with
    `allowBare={false}` below rather than the bare default, and its
    dual-composition absence today is pinned in
    `__tests__/semantic-ritxit-scan-wiring.component.test.ts` with a view
    model that actually carries the `ritXit`/`scan` groups (a fixture that
    cannot see the surface would repeat the bug that canon exists to catch).
    `'ritXitScan'` becomes DECLARABLE with this slice, and `desktop-v2`
    declared it in MOR-1367 (S8); the cockpit still declares none.
  -->
  {#snippet ritXitScanSurface(part: RitXitScanSurfacePart = 'all')}
    {#if (part !== 'scan' && view?.ritXit) || (part !== 'rit-xit' && view?.scan)}
      <RitXitScanSurface
        {view} {ritDomain} {scanCapable} {scanTypeValues} {scanResumeValues} {part}
        handles={ritXitInstruments}
        onRitOffsetChange={ritXitIntents.onRitOffsetChange}
        onXitOffsetChange={ritXitIntents.onXitOffsetChange}
        onScanStart={(type) => scanIntents.onScanStart(type)}
        onScanStop={scanIntents.onScanStop}
        onDfSpanChange={(span) => scanIntents.onDfSpanChange(span)}
        onResumeModeChange={(mode) => scanIntents.onResumeChange(mode)}
      />
    {/if}
  {/snippet}
  {#snippet groupedRitXitScanSurface()}{@render ritXitScanSurface()}{/snippet}

  <!--
    MOR-1310 (vocabulary slice 9B) — SAFETY-CRITICAL. Same structural gate as
    the surfaces above, and the SAME control-bearing status as
    `rxAudioSurface`: this surface is control-bearing, the DUAL composition's
    only layout (`dual-receiver-cockpit.ts`) declares no `cwKeyer` zone, and
    the MOR-1069 cockpit rule is that every focusable
    control lives inside a declared zone with rx-tx last in the tab order.
    Mounted bare in the dual composition it would break both clauses — which
    is why MOR-2150 mounts it with `allowBare={false}` below instead; folded
    into the rx-tx zone it would put a keyer slider between the operator and
    the unkey button. `'cwKeyer'` became DECLARABLE with this slice, and
    `desktop-v2` declared it in MOR-1368 (S9) — which, per that manifest's own
    SAFETY note, makes `CwKeyerSurface` the sole break-in affordance on the
    flagship skin. The cockpit gains the surface the moment ITS manifest
    declares a zone — a layout decision, separately reviewed, exactly as
    rxAudio left it. Its absence from
    the dual composition is pinned by name in
    `__tests__/semantic-cw-keyer-wiring.component.test.ts`.

    It takes NO authority snapshot and no key intent: break-in is a SETTING,
    gated inside the surface on its own reading alone (MOR-5396 — the band
    table is information and never disables it), and the key/unkey authority
    stays the single `<RxTxSurface>` above (decomposition R9).
  -->
  {#snippet cwKeyerSurface(showKeyerSpeed = true, showPitchHz = true, standard = false)}
    {#if view?.cwKeyer}
      <CwKeyerSurface
        {view}
        continuousHandles={cwKeyerInstruments}
        {showKeyerSpeed}
        {showPitchHz}
        {standard}
        {breakInDelayFeedback}
        {autoTuneAvailable}
        {breakInChoices}
        {breakInDelaySteps}
        onBreakInMode={(mode) => cwIntents.onBreakInModeChange(mode)}
        onLevelChange={(field, value) => CW_LEVEL_INTENT[field](value)}
        onApfOn={(on) => cwIntents.onApfChange(on ? 1 : 0)}
        onTwinPeakToggle={() => cwIntents.onTwinPeakToggle()}
        onReversePaddleToggle={() => cwIntents.onReversePaddleToggle()}
        onAutoTune={cwIntents.onAutoTune}
      />
    {/if}
  {/snippet}

  <!--
    MOR-6204 (Memory window). Unlike every surface above, `memory` carries no
    MOR-1262 RadioViewModel group — the radio place is fed from observed
    runtime state (`memoryRadio`/`memoryRx`), the local place from the
    browser catalogue, and tuning rides the existing `makeMemoryHandlers()`
    intents plus the shipped absolute VFO/mode intents. The dialog lives at
    the composition root below, outside every zone, so the zone button, the
    sidebar panels and the phone chip all open the same window. Nothing in
    the handlers' behaviour changes.
  -->
  {#snippet memorySurface()}
    <!-- MOR-6204: the window opens from this button; the dialog itself lives
         at the composition root below, so the sidebar panels and the phone
         chip open the same window and its single book. The ONE shared
         opener (never a bare grey button), the same control the sidebar
         MEMORY panels mount, with the same inner spacing. -->
    <MemoryOpenButton />
  {/snippet}

  {#snippet repeaterSurface()}
    <RepeaterSurface
      {view}
      pending={repeaterPending}
      onToneModeChange={selectToneMode}
      onShiftChange={selectShift}
      onToneFreqStep={stepToneFreqFor}
      onOffsetStep={stepOffsetFor}
    />
  {/snippet}

  <!--
    MOR-1312 (vocabulary slice 12B). Same structural gate and same reasoning
    as `txAuxSurface`/`metersSurface` above: the surface mounts only when the
    view model actually carries the MOR-1301 `scopeDisplay` group, so a radio
    with neither a hardware scope nor an audio-FFT source renders the
    pre-1312 element shape exactly. Mounted in BOTH compositions with the
    DEFAULT `allowBare` (unlike `rxAudio`'s MOR-2150 `allowBare={false}`) —
    the `meters`/`txAux` shape — and zoned wherever `zoneOwning()` finds a
    zone carrying `scopeDisplay`, which
    `desktop-v2` has declared as `scope-display` since MOR-1365 (S6a); bare
    otherwise, including the dual composition, whose only layout
    (`dual-receiver-cockpit.ts`) declares none:
    `ScopeDisplaySurface` renders zero focusable elements (pinned in
    `__tests__/ScopeDisplaySurface.test.ts` and re-pinned below at the
    composed-tree level), so it carries none of the MOR-1069 tab-order risk a
    control-bearing surface would. `'scopeDisplay'` becomes DECLARABLE with
    this slice, so a manifest gains the surface the moment it declares a zone
    for it — a layout decision, separately reviewed, exactly as
    txAux/meters/rxAudio left it.

    It takes NO intent callbacks: a source/health/hardware readout has no
    action to offer (v3 ADR invariant 11).
  -->
  {#snippet scopeDisplaySurface()}
    {#if view?.scopeDisplay}
      <ScopeDisplaySurface {view} />
    {/if}
  {/snippet}

  <!--
    MOR-1311 (vocabulary slice 11B, the LAST B-slice of the vocabulary
    program). Same mounting canon as `ritXitScanSurface`/`cwKeyerSurface`
    above: control-bearing, and the DUAL composition's only layout
    (`dual-receiver-cockpit.ts`) declares no `scopeControls` zone, so per the
    MOR-1304 ruling's option (i) MOR-2150 mounts it with `allowBare={false}`
    below — never bare in the dual composition — and it currently renders
    NOTHING there, pinned by name in
    `__tests__/semantic-scope-controls-wiring.component.test.ts` and in
    `skins/dual-receiver-cockpit/__tests__/DualReceiverCockpit.component
    .test.ts`'s MOR-2150 describe block. No longer bare under `desktop-v2`,
    which declared this zone in MOR-1370 (S6b-2). `sdr-test` also declares this zone; the remaining
    single-composition layouts (`mobile`/`lcd-*`) keep their existing bare path.
  -->
  {#snippet scopeControlsSurface(screenGroup?: MoreScreenSnippet, rowTail?: Snippet, moreAsSheet = false, refOffset?: ScopeRefOffset)}
    {#if view?.scopeControls}
      <ScopeControlsSurface
        {...scopeFiniteRendererSelection}
        {view}
        moreScreen={screenGroup}
        {rowTail}
        {moreAsSheet}
        onToggleChange={(field, next) => SCOPE_TOGGLE_INTENT[field](next)}
        onChoiceChange={(field, value) => SCOPE_CHOICE_INTENT[field](value)}
        spanHz={runtime.scope?.spanControl?.spanHz ?? null}
        onSpanChange={scopeIntents.onSpanChange}
        onSpeedChange={scopeIntents.onSpeedChange}
        onRefChange={scopeIntents.onRefChange}
        {refOffset}
      />
    {/if}
  {/snippet}

  {#snippet zonedScopeControls()}
    {@render zoned('scopeControls', view?.scopeControls !== undefined, scopeControlsSurface, allowBareSurfaces)}
  {/snippet}

  {#snippet txAuxFiniteComposition(txAuxScalars: TxAuxScalarHandles)}
  <TxAuxFiniteHost
    {...txAuxFiniteRendererSelection} {view} tx={txState}
    onToggle={(field) => TX_AUX_TOGGLE_INTENT[field]()} onAtuTune={requestAtuTune}
  >
  {#snippet children(txAuxInstruments)}
  {#snippet txAuxBody()}{@render txAuxSurface(txAuxInstruments, txAuxScalars)}{/snippet}
  {#snippet hostedVfo(
    appearance: InstrumentVfoAppearance,
    allowBare = allowBareSurfaces,
    operationControls?: Snippet<[vfoMemory: Snippet | undefined]>,
  )}
    {#snippet body()}{@render vfoSurface(
      appearance,
      selectedFiniteAppearance === undefined ? undefined : operationControls,
    )}{/snippet}
    {@render zoned('vfo', view !== null && singleOrder.includes('vfo'), body, allowBare)}
  {/snippet}
  {#snippet hostedRxTx(
    allowBare = allowBareSurfaces, chrome?: PanelChrome, standardTxLayout?: StandardTxLayout,
  )}
    {#snippet body()}
      {@render rxTxSurface(standardTxLayout !== undefined)}
      {#if standardTxLayout && view?.txAux}
        {@render standardTxLayout(txAuxInstruments, txAuxScalars, {
          rfPower: view.txAux.rfPower.availability.structural,
          micGain: view.txAux.micGain.availability.structural,
          driveGain: view.txAux.driveGain.availability.structural,
          voxGain: view.txAux.voxGain.availability.structural,
          antiVoxGain: view.txAux.antiVoxGain.availability.structural,
          voxDelay: view.txAux.voxDelay.availability.structural,
          compressorLevel: view.txAux.compressorLevel.availability.structural,
          monitorLevel: view.txAux.monitorLevel.availability.structural,
        })}
      {/if}
    {/snippet}
    {@render zoned('rxTx', view !== null && singleOrder.includes('rxTx'), body, allowBare, chrome)}
  {/snippet}
  {#snippet hostedTxAux(
    instrumentLayout: Snippet, allowBare = allowBareSurfaces, chrome?: PanelChrome,
  )}
    {#snippet body()}
      {@render instrumentLayout()}
      {@render txAuxSurface(txAuxInstruments, txAuxScalars, false, false)}
    {/snippet}
    {@render zoned('txAux', view?.txAux !== undefined, body, allowBare, chrome)}
  {/snippet}
  {#snippet hostedMeters(allowBare = allowBareSurfaces, chrome?: PanelChrome)}
    {@render zoned('meters', view?.meters !== undefined, metersSurface, allowBare, chrome)}
  {/snippet}
  {#snippet hostedRxAudio(
    allowBare = allowBareSurfaces, finiteLayout?: RxAudioFiniteLayout, chrome?: PanelChrome,
  )}
    {#snippet body()}{@render rxAudioSurface(finiteLayout)}{/snippet}
    {@render zoned('rxAudio', view?.rxAudio !== undefined, body, allowBare, chrome)}
  {/snippet}
  {#snippet hostedRfFrontEnd(
    allowBare = allowBareSurfaces, finiteLayout?: RfFrontEndFiniteLayout, chrome?: PanelChrome,
  )}
    {#snippet body()}{@render rfFrontEndSurface(finiteLayout)}{/snippet}
    <!-- Standard's finite layout includes AGC. Its DSP fact therefore extends
         this hosted frame's presence without making grouped RF surfaces claim
         an RF-front-end group the radio does not have. -->
    {@render zoned(
      'rfFrontEnd',
      view?.rfFrontEnd !== undefined
        || (finiteLayout !== undefined && view?.dsp?.agcMode.availability.structural === true),
      body, allowBare, chrome,
    )}
  {/snippet}
  {#snippet hostedFilter(
    allowBare = allowBareSurfaces, finiteLayout?: FilterFiniteLayout, chrome?: PanelChrome,
    filterLayout?: FilterFiniteLayout, filterChrome?: PanelChrome,
  )}
    {#if filterLayout && filterChrome}
      {#snippet splitBody()}
        <SemanticControlPanel surface="filter" title="MODE" {...chrome}>
          <ModeSurface handles={filterInstruments} finiteLayout={finiteLayout} />
        </SemanticControlPanel>
        <SemanticControlPanel surface="filter" title="FILTER" {...filterChrome}>
          {#if view}<FilterSurface
            {view} handles={filterInstruments} finiteLayout={filterLayout} part="filter"
            {filterWidthFeedback} {ifShiftFeedback} {pbtInnerFeedback} {pbtOuterFeedback}
            onFilterWidthChange={filterIntents.onFilterWidthChange}
            onWidthReset={filterWidthRadioDefault ? filterIntents.onFilterWidthReset : undefined}
            onIfShiftChange={filterIntents.onIfShiftChange}
            onPbtInnerChange={filterIntents.onPbtInnerChange}
            onPbtOuterChange={filterIntents.onPbtOuterChange}
            onPbtReset={filterIntents.onPbtReset}
            onNarrowToggle={filterIntents.onNarrowToggle}
            {pendingNarrow}
          />{/if}
        </SemanticControlPanel>
      {/snippet}
      {@render zoned(
        'filter', view?.modeFilter !== undefined || view?.filterPassband !== undefined,
        splitBody, allowBare, undefined, false,
      )}
    {:else}
      {#snippet body()}{@render filterSurface(finiteLayout)}{/snippet}
      {@render zoned(
        'filter', view?.modeFilter !== undefined || view?.filterPassband !== undefined,
        body, allowBare, chrome,
      )}
    {/if}
  {/snippet}
  {#snippet hostedDsp(
    allowBare = allowBareSurfaces, finiteLayout?: DspFiniteLayout,
    scalarLayout?: DspScalarLayout, chrome?: PanelChrome, part: DspSurfacePart = 'all',
    compactAgcTime = false,
  )}
    {#snippet body()}{@render dspSurface(finiteLayout, scalarLayout, part, compactAgcTime)}{/snippet}
    {@render zoned('dsp', view?.dsp !== undefined, body, allowBare, chrome)}
  {/snippet}
  {#snippet hostedBand(
    allowBare = allowBareSurfaces, controlLayout?: BandControlLayout, chrome?: PanelChrome,
  )}
    {#snippet body()}{@render bandSurface(controlLayout)}{/snippet}
    {@render zoned('band', view?.band !== undefined, body, allowBare, chrome)}
  {/snippet}
  {#snippet hostedAntenna(
    allowBare = allowBareSurfaces, controlLayout?: Snippet, chrome?: PanelChrome,
  )}
    {#snippet body()}{@render antennaSurface(controlLayout)}{/snippet}
    {@render zoned(
      'antenna', view?.antenna !== undefined || (controlLayout !== undefined && runtime.caps?.antennas === 1),
      body, allowBare, chrome,
    )}
  {/snippet}
  {#snippet hostedRitXitScan(
    allowBare = allowBareSurfaces, chrome?: PanelChrome, part: RitXitScanSurfacePart = 'all',
  )}
    {#snippet body()}{@render ritXitScanSurface(part)}{/snippet}
    {@render zoned(
      'ritXitScan', (part !== 'scan' && view?.ritXit !== undefined)
        || (part !== 'rit-xit' && view?.scan !== undefined),
      body, allowBare, chrome,
    )}
  {/snippet}
  {#snippet hostedCwKeyer(
    allowBare = allowBareSurfaces, showKeyerSpeed = true, chrome?: PanelChrome,
    instrumentLayout?: Snippet, standard = false,
  )}
    {#snippet body()}
      {#if instrumentLayout}{@render instrumentLayout()}{/if}
      {@render cwKeyerSurface(showKeyerSpeed, showKeyerSpeed, standard)}
    {/snippet}
    {@render zoned('cwKeyer', view?.cwKeyer !== undefined, body, allowBare, chrome)}
  {/snippet}
  {#snippet hostedMemory(allowBare = allowBareSurfaces, chrome?: PanelChrome)}
    {@render zoned('memory', true, memorySurface, allowBare, chrome)}
  {/snippet}
  {#snippet hostedRepeater(allowBare = allowBareSurfaces, chrome?: PanelChrome)}
    {@render zoned('repeater', repeaterReceiver(view) !== null, repeaterSurface, allowBare, chrome)}
  {/snippet}
  {#snippet hostedScopeDisplay(allowBare = allowBareSurfaces)}
    {@render zoned('scopeDisplay', view?.scopeDisplay !== undefined, scopeDisplaySurface, allowBare)}
  {/snippet}
  {#snippet hostedScopeControls(allowBare = allowBareSurfaces, screenGroup?: MoreScreenSnippet, rowTail?: Snippet, moreAsSheet = false, refOffset?: ScopeRefOffset)}
    <!-- MOR-2545 PR2: the toolbar-hosted row hands its screen-only group in
         through the SECOND parameter, so `zoned()` (which renders its body
         argument-less) gets a closing snippet. MOR-2545 PR3: the row TAIL
         (STEP · BANDS · spacer · AVG/PEAK quick keys) rides the THIRD
         parameter into the one row, between the receiver capsule and the
         [MORE ▾] key. MOR-2987: the FOURTH parameter opts the ⋯ menu into
         a BottomSheet (the phone layout); desktop callers omit it. -->
    {#snippet zonedBody()}
      {@render scopeControlsSurface(screenGroup, rowTail, moreAsSheet, refOffset)}
    {/snippet}
    {@render zoned('scopeControls', view?.scopeControls !== undefined, zonedBody, allowBare)}
  {/snippet}

  {#if externalPresentation}
    {#key externalPresentation}
      <HostedFaceInstrumentBridge
        component={externalPresentation.component}
        {receiverInstruments}
        {vfoOperations}
        {txAuxScalars}
        {stationMeters}
        meterAppearance={externalPresentation.record.appearances.meter}
        receiverAdmitted={surfacePlan() !== null && zoneOwning('vfo') !== null}
        vfoOperationsAdmitted={surfacePlan() !== null && zoneOwning('vfo') !== null}
        txAuxAdmitted={surfacePlan() !== null && zoneOwning('txAux') !== null}
        stationMetersAdmitted={surfacePlan() !== null && zoneOwning('meters') !== null}
      />
    {/key}
  {:else if hostedChildren}
    {@render hostedChildren({
      vfo: hostedVfo,
      vfoOperations,
      rxTx: hostedRxTx,
      txAuxControls: hostedTxAux,
      txAuxScalars,
      txAuxInstruments,
      receiverInstruments,
      rxAudioInstruments,
      rfFrontEndInstruments,
      dspInstruments,
      agcModePresent: view?.dsp?.agcMode.availability.structural === true,
      meters: hostedMeters,
      rxAudio: hostedRxAudio,
      rfFrontEnd: hostedRfFrontEnd,
      filter: hostedFilter,
      dsp: hostedDsp,
      band: hostedBand,
      bandInstruments,
      bandTabs,
      vfoSelect: hasVfoKeyPair(runtime.caps) ? { MAIN: mainVfoSelect } : {},
      antenna: hostedAntenna,
      antennaInstruments,
      antennaLayout,
      ritXitScan: hostedRitXitScan,
      ritXitInstruments,
      cwKeyerInstruments,
      cwKeyer: hostedCwKeyer,
      memory: hostedMemory,
      repeater: hostedRepeater,
      scopeDisplay: hostedScopeDisplay,
      scopeControls: hostedScopeControls,
      scopeControlsHasAutoFloor: view?.scopeControls !== undefined && selectedFiniteAppearance === undefined
        && (zoneOwning('scopeControls') !== null || allowBareSurfaces),
      txFaultRecovery,
      modInputTxWarning: txAdjacentAlerts,
      managedScope: managedScopeRegionValue,
    })}
  {:else if strips === 'dual'}
    <!--
      MOR-1258: the zone now carries RxTxSurface AND the two TX-adjacent
      alerts that used to sit at the bottom of this component, unzoned.
      TxAuxSurface stays OUTSIDE this zone — it mounts through `zoned()` in
      its OWN `tx-aux` zone, which the cockpit manifest has declared since
      MOR-1336 — so it renders after the rx-tx zone rather than between
      RxTxSurface and the alerts,
      which is the one DOM-order change this ticket makes: the alerts move
      up to sit beside RxTxSurface instead of after TxAuxSurface.
    -->
    <!--
      MOR-1082: only the SURFACE is workspace-gated. The TX-adjacent alerts
      stay unconditional — they are not a semantic surface, and the MOD-input
      preflight in particular must warn regardless of any presentation
      preference. In every shipped layout `rxTx` is `requiredSemanticSurfaces`
      and exactly one zone mounts it, so the plan refuses to hide it anyway;
      the gate is here so the rule is enforced where it is read, not assumed.
    -->
    <div class="rx-tx-zone" data-zone-id="rx-tx">
      {#if zoneShows('rx-tx', 'rxTx')}{@render rxTxSurface()}{/if}
      <!-- MOR-1784: behind the surface that prints the fault, ahead of the
           MOD-input banner; outside the workspace gate, like the alerts. -->
      {@render txFaultRecovery()}
      {@render txAdjacentAlerts()}
    </div>
    {@render zoned('txAux', view?.txAux !== undefined, txAuxBody)}
    {@render zoned('meters', view?.meters !== undefined, metersSurface)}
    <!--
      MOR-2150. The nine remaining optional surfaces, mounted zone-only
      (`allowBare=false`): a control-bearing surface must never render bare
      here (MOR-1069 above `zoned()`), so each renders only where a layout's
      manifest declares a zone for it. `dual-receiver-cockpit.ts` declares
      none of the nine, so every one of these currently renders nothing —
      pinned in `skins/dual-receiver-cockpit/__tests__/
      DualReceiverCockpit.component.test.ts`'s MOR-2150 describe block, which
      also proves the positive case (a zone that DOES declare one) against a
      synthetic plan, since no shipped manifest does yet.
    -->
    {@render zoned('rxAudio', view?.rxAudio !== undefined, rxAudioSurface, false)}
    {@render zoned(
      'filter', view?.modeFilter !== undefined || view?.filterPassband !== undefined, filterSurface,
      false,
    )}
    {@render zoned('dsp', view?.dsp !== undefined, groupedDspSurface, false)}
    {@render zoned('rfFrontEnd', view?.rfFrontEnd !== undefined, rfFrontEndSurface, false)}
    {@render zoned('band', view?.band !== undefined, bandSurface, false)}
    {@render zoned('antenna', view?.antenna !== undefined, antennaSurface, false)}
    {@render zoned(
      'ritXitScan', view?.ritXit !== undefined || view?.scan !== undefined, groupedRitXitScanSurface, false,
    )}
    {@render zoned('cwKeyer', view?.cwKeyer !== undefined, cwKeyerSurface, false)}
    {@render zoned('scopeDisplay', view?.scopeDisplay !== undefined, scopeDisplaySurface)}
    {@render zoned('scopeControls', view?.scopeControls !== undefined, scopeControlsSurface, false)}
  {:else}
    {#if regions}
      {#if singleOrder.includes('vfo')}
        {@render zoned('vfo', view !== null, vfoSurface)}
      {/if}
      <div class:desktop-controls-left={vfoAppearance !== 'semantic'} class:region-passthrough={vfoAppearance === 'semantic'}>
      {@render zoned('rfFrontEnd', view?.rfFrontEnd !== undefined, rfFrontEndSurface, allowBareSurfaces)}
      {@render zoned(
        'filter', view?.modeFilter !== undefined || view?.filterPassband !== undefined, filterSurface,
        allowBareSurfaces,
      )}
      {@render zoned('band', view?.band !== undefined, bandSurface, allowBareSurfaces)}
      {@render zoned('antenna', view?.antenna !== undefined, antennaSurface, allowBareSurfaces)}
      {@render zoned(
        'ritXitScan', view?.ritXit !== undefined || view?.scan !== undefined, groupedRitXitScanSurface,
        allowBareSurfaces,
      )}
      {#if regionExtras}{@render regionExtras('left')}{/if}
      </div>
      <div class:desktop-controls-center={vfoAppearance !== 'semantic'} class:region-passthrough={vfoAppearance === 'semantic'}>
      {#if !scopeControlsInRegionContent || !regionContent}
        {@render zonedScopeControls()}
      {/if}
      {@render zoned('scopeDisplay', view?.scopeDisplay !== undefined, scopeDisplaySurface, allowBareSurfaces)}
      {#if regionContent}
        {@render regionContent(scopeControlsInRegionContent ? zonedScopeControls : undefined, managedScopeRegionValue)}
      {/if}
      </div>
      <div class:desktop-controls-right={vfoAppearance !== 'semantic'} class:region-passthrough={vfoAppearance === 'semantic'}>
      {#if singleOrder.includes('rxTx')}
        {@render zoned('rxTx', view !== null, rxTxSurface)}
      {/if}
      {@render txFaultRecovery()}
      {@render txAdjacentAlerts()}
      {@render zoned('rxAudio', view?.rxAudio !== undefined, rxAudioSurface, allowBareSurfaces)}
      {@render zoned('dsp', view?.dsp !== undefined, groupedDspSurface, allowBareSurfaces)}
      {@render zoned('cwKeyer', view?.cwKeyer !== undefined, cwKeyerSurface, allowBareSurfaces)}
      {@render zoned(
        'txAux', view?.txAux !== undefined, txAuxBody, allowBareSurfaces,
      )}
      {#if regionExtras}{@render regionExtras('right')}{/if}
      </div>
      {@render zoned('meters', view?.meters !== undefined, metersSurface, allowBareSurfaces)}
    {:else}
    <!--
      Single/default path (sdr-test / LCD / mobile). No zone CONTAINS the
      alerts here (MOR-1069 — the dual composition's `.rx-tx-zone` has no twin
      on this path), so they keep their pre-MOR-1258 position and order,
      unchanged.

      MOR-1082: `singleOrder` is the plan flattened in zone-declaration order,
      falling back to the composed order whenever no plan is resolved — so an
      unresolved plan renders exactly the sequence this path renders today, and
      a per-zone reorder lands here. On a layout whose zones hold one surface
      each that flattening is what ORDERS the zones; on one whose single zone
      mounts both (mobile `portrait-deck`) it is what reorders within it.
      LCD's `control-column` still declares both surfaces, but with
      `deferRxTx` the rxTx half renders in the shell's transmit bar, not here
      (MOR-6666) — a saved zone order cannot move it back.

      This branch has no desktop columns, so mount order is the tab order.
      MOR-1082: an explicit plan is the order — `singleOrder` already flattens
      zone declarations, and a zone that mounts both surfaces (mobile
      `portrait-deck`) may put rxTx first. MOR-1347's rx-tx-last rule applies
      only where no plan orders these surfaces: the zone-less direct mount.
    -->
    {#each singleOrder as surface (surface)}
      {#if surface === 'vfo' || (surface === 'rxTx' && surfacePlan() !== null)}
        {#if surface === 'vfo'}
          {@render vfoSurface()}
        {:else}
          {#if !deferRxTx}
            {@render rxTxSurface()}
            {@render txFaultRecovery()}
          {/if}
        {/if}
      {/if}
    {/each}
    <!-- MOR-2231 (step 1, batch 5): the twelve OPTIONAL surfaces take
         `allowBareSurfaces` (see its declaration above) instead of the bare
         default. `vfo`/`rxTx` above keep the default: they are in
         `requiredSemanticSurfaces`, which `resolveSurfacePlan` force-restores,
         so no plan can leave either without a zone. -->
    {@render zoned(
      'txAux', view?.txAux !== undefined, txAuxBody, allowBareSurfaces,
    )}
    {@render zoned('meters', view?.meters !== undefined, metersSurface, allowBareSurfaces)}
    {@render zoned('rxAudio', view?.rxAudio !== undefined, rxAudioSurface, allowBareSurfaces)}
    {@render zoned(
      'filter', view?.modeFilter !== undefined || view?.filterPassband !== undefined, filterSurface,
      allowBareSurfaces,
    )}
    {@render zoned('dsp', view?.dsp !== undefined, groupedDspSurface, allowBareSurfaces)}
    {@render zoned('rfFrontEnd', view?.rfFrontEnd !== undefined, rfFrontEndSurface, allowBareSurfaces)}
    {@render zoned('band', view?.band !== undefined, bandSurface, allowBareSurfaces)}
    {@render zoned('antenna', view?.antenna !== undefined, antennaSurface, allowBareSurfaces)}
    {@render zoned(
      'ritXitScan', view?.ritXit !== undefined || view?.scan !== undefined, groupedRitXitScanSurface,
      allowBareSurfaces,
    )}
    {@render zoned('cwKeyer', view?.cwKeyer !== undefined, cwKeyerSurface, allowBareSurfaces)}
    {@render zoned('scopeDisplay', view?.scopeDisplay !== undefined, scopeDisplaySurface, allowBareSurfaces)}
    {@render zoned(
      'scopeControls', view?.scopeControls !== undefined, scopeControlsSurface,
      allowBareSurfaces,
    )}
    {#if surfacePlan() === null}
      {#each singleOrder as surface (surface)}
        {#if surface === 'rxTx' && !deferRxTx}
          {@render rxTxSurface()}
        {/if}
      {/each}
      <!-- MOR-1347: no plan orders these surfaces, so mount order is the tab
           order and rx-tx stays last once optional surfaces such as rx-audio
           have mounted. Fault recovery still follows the key immediately, and
           still renders when rxTx is absent. MOR-7188: with `deferRxTx` both
           notices ride in the bar instead — nothing renders inline. -->
      {#if !deferRxTx}
        {@render txFaultRecovery()}
      {/if}
    {/if}
    {#if !deferRxTx}
      {@render txAdjacentAlerts()}
    {/if}
    {/if}
  {/if}
  {/snippet}
  </TxAuxFiniteHost>
  {/snippet}
  <TxAuxScalarHost
    {view} levelFeedback={txAuxLevelFeedback} rfPowerFeedback={rfPowerFeedback}
    rfPowerScale={rfPowerBandScale}
    onLevelChange={(field, value) => TX_AUX_LEVEL_INTENT[field](value)}
    scalarAppearance={externalPresentation?.record.appearances.scalar}
    presentationIsCurrent={externalPresentation?.isCurrent}
  >
  {#snippet children(txAuxScalars)}
    {@render txAuxFiniteComposition(txAuxScalars)}
  {/snippet}
  </TxAuxScalarHost>
  {/if}
  {/snippet}
  </RitXitScanInstrumentHost>
  {/snippet}
  </DspScalarHost>
  {/snippet}
  </DspInstrumentHost>
  {/snippet}
  </CwKeyerInstrumentHost>
  {/snippet}
  </AntennaInstrumentHost>
  {/snippet}
  </BandInstrumentHost>
  {/snippet}
  </FilterInstrumentHost>
  {/snippet}
  <VfoOperationSeatHost
    {...vfoFiniteRendererSelection} input={vfoOperationInput} scheme={view?.vfoScheme ?? null}
    presentationIsCurrent={externalPresentation?.isCurrent}
  >
    {#snippet children(vfoOperations)}
      {@render vfoInstrumentComposition(vfoOperations)}
    {/snippet}
  </VfoOperationSeatHost>
  {/snippet}
  </RfFrontEndInstrumentHost>
  {/snippet}
  </RxAudioInstrumentHost>
  {/snippet}
  </ReceiverInstrumentHost>
  {/snippet}
  </StationMeterInstrumentHost>
</div>

<style>
  .region-passthrough { display: contents; }
  /* Layout only — the surfaces own their own presentation. */
  .semantic-surfaces {
    display: flex;
    flex-direction: column;
    gap: 8px;
    height: 100%;
    overflow: auto;
    font-family: 'Roboto Mono', monospace;
    color: var(--v2-text-primary, #e8e8e8);
  }
  .semantic-surfaces.hosted { display: contents; }
  /* MOR-1784: structure only — the action and the sentence that explains it
     stack as one block, so neither can be read without the other. */
  .tx-fault-recovery {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 4px;
  }
  .tx-fault-note {
    margin: 0;
    font-size: 0.85em;
  }
  /* MOR-1067: two borderless channel strips sharing one optical left margin —
     the RxTxSurface below stays a single shared block, outside this grid. */
  .channel-strips {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(0, 1fr));
    gap: 8px;
  }
  /* MOR-1069: no `display: contents` any more — the zone only exists in the
     dual composition now, and it must be a real box there so the cockpit can
     place it. MOR-1258: the zone now stacks RxTxSurface with the two
     TX-adjacent alerts it gained, so it owns this minimal layout — the
     alerts and RxTxSurface still each own their own internal presentation. */
  .rx-tx-zone {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  /* MOR-1336: a declared zone must be a real box the arrangement can place —
     the MOR-1069 lesson that an inert `display: contents` wrapper cannot be a
     grid/flex item. Layout only; the surface owns its own presentation. */
  .surface-zone {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .channel-strip[data-strip-active='true'] {
    border-left: 2px solid var(--v2-accent-cyan, #00d4ff);
    padding-left: 6px;
  }

  /* MOR-1260: the bar is a shape, so forced-colors cannot flatten it. */
  @media (forced-colors: active) {
    .channel-strip[data-strip-active='true'] { border-left-color: CanvasText; }
  }

  .strip-unavailable {
    margin: 0 0 4px;
    font-size: 11px;
  }
</style>

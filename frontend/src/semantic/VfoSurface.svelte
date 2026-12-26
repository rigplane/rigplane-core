<!--
  VfoSurface — pure semantic rendering of the VFO facts on `RadioViewModel`
  (MOR-1062 contract): frequency, receiver/slot identity, mode/filter,
  active state, per-VFO TX-target marker, and the orthogonal split/dual-watch
  facts. Emits selection/toggle INTENTS via callback props; no store,
  transport, capability, skin, or manufacturer knowledge (v3 ADR, MOR-1063).
  txTarget/txPermit (reasoned TX confirmation) and any TX action belong to
  the sibling RX/TX surface, not here.

  Two-level gating (MOR-977): a selection control is ABSENT when there is
  structurally nothing to choose (single-VFO topology, or already active)
  and DISABLED when the slot identity is unobserved (`slot.kind ===
  'unknown'`) — never fabricate an A/B id. Split/dual-watch toggles are
  always structurally present but DISABLED while unobserved, rendered as
  an explicit tri-state — never defaulted to "off".

  Two optional props exist only for callers that mount ONE SURFACE PER
  RECEIVER over a sliced view model (MOR-1067's dual-receiver cockpit);
  both default to the unsliced behaviour byte-for-byte. `selectionPoolSize`
  keeps the "structurally nothing to choose" gate reading the whole radio
  rather than the slice, and `showRadioWideFacts` lets such a caller render
  the radio-wide split/dual-watch/active-receiver facts exactly once.
-->
<script module lang="ts">
  import type { ReceiverId, VfoSlot } from './radio-view-model';

  export interface VfoSelection {
    receiver: ReceiverId;
    slot: VfoSlot;
  }

  /** MOR-1481: per-instance counter for disabled-reason `aria-describedby`
   *  targets, same convention as `TxAuxSurface`'s own `sequence` — several
   *  mounted surfaces (dual-receiver cockpit) must not collide. */
  let sequence = 0;
</script>

<script lang="ts">
  import type { Snippet } from 'svelte';
  import { t } from '$lib/i18n';
  import enUS from '$lib/i18n/locales/en-US.json' with { type: 'json' };
  import jaJP from '$lib/i18n/locales/ja-JP.json' with { type: 'json' };
  import ruRU from '$lib/i18n/locales/ru-RU.json' with { type: 'json' };
  import FrequencyDisplayInteractive from '../primitives/frequency/FrequencyDisplayInteractive.svelte';
  import LinearSMeter from '../components-v2/meters/LinearSMeter.svelte';
  import type { SignalMeterFrame } from '../components-v2/meters/signal-meter-motion.svelte';
  import VfoPanel, { type VfoPanelSections } from '../components-v2/vfo/VfoPanel.svelte';
  import { formatRitOffset } from '../components-v2/vfo/vfo-utils';
  import type { RemoteSegment } from '../components/spectrum/band-plan-logic';
  import { HardwareButton } from '$lib/Button';
  import VfoIndicatorRow from './VfoIndicatorRow.svelte';
  import VfoOperationGroup from './VfoOperationGroup.svelte';
  import { formatKnownLevel, levelFormatsBelowMax } from './format-level';
  import { RF_FRONT_END_LEVELS } from './rf-front-end-instruments';
  import {
    invokeVfoOperation,
    projectVfoOperations,
    type VfoOperationIntent,
    type VfoOperationProjectionInput,
  } from './vfo-operation-projection';
  import type { ReceiverInstrumentHandles } from './ReceiverInstrumentHost.svelte';
  import { splitFrequencyToDigits, groupDigitsForDisplay } from '../primitives/frequency/frequency-tuning';
  import MemoryTag from '../primitives/memory-tag/MemoryTag.svelte';
  import { renderSlot } from './design-language-renderers';
  import { observationValue, readingText, readingValue } from '../primitives/reading-text';
  import type { MeterContinuitySession } from '../primitives/meters/meter-ballistics.svelte';
  import { slotMemoryTag } from './radio-display-model';
  import type {
    BooleanFact, DisplayObservation, DspField, TxAuxField,
    RadioViewModel, ReceiverIndicatorViewModel, VfoViewModel,
  } from './radio-view-model';

  type ReceiveBandSegment = Pick<RemoteSegment, 'start' | 'end' | 'label' | 'layer'>;

  function receiveBandLabel(
    hz: number, profileBand: string | null, segments: readonly ReceiveBandSegment[],
  ): string {
    // Profiles may name their general coverage, airband or wide FM entries.
    const profileLabel = profileBand?.toUpperCase();
    if (profileLabel && !['GEN', 'AIR', 'WFM'].includes(profileLabel)) return profileLabel;

    const covers = (segment: ReceiveBandSegment) =>
      Number.isFinite(segment.start) && Number.isFinite(segment.end)
      && hz >= segment.start && hz <= segment.end && typeof segment.label === 'string' && segment.label !== '';
    const match = segments.find((segment) => segment?.layer === 'broadcast' && covers(segment))
      ?? segments.find((segment) => segment?.layer === 'utility' && covers(segment));
    return match?.label.toUpperCase() ?? profileLabel ?? 'GEN';
  }

  interface Props {
    receiveBandSegments?: readonly ReceiveBandSegment[];
    viewModel: RadioViewModel;
    appearance?: 'semantic' | 'sdr' | 'standard';
    onSelectVfo?: (target: VfoSelection) => void;
    /** Standard-face digit activation with exact VFO identity and focus return node. */
    onOpenFrequencyEntry?: (target: VfoSelection, trigger: HTMLElement) => void;
    onToggleSplit?: () => void;
    onToggleDualWatch?: () => void;
    /**
     * MOR-1067: how many VFOs the operator can choose BETWEEN across the WHOLE
     * radio. Defaults to `viewModel.vfos.length` — for an unsliced view model
     * those are the same number, so the default path is unchanged. A
     * dual-receiver channel strip passes the whole model's count: its slice
     * holds one VFO, but the radio still has something to choose, and the
     * MOR-977 structural gate must not read a per-receiver SLICE as "there is
     * structurally nothing to choose" and render the control ABSENT.
     */
    selectionPoolSize?: number;
    /**
     * MOR-1067: split / dual-watch / active-receiver are radio-WIDE facts, not
     * per-receiver ones. A cockpit that mounts one surface per receiver must
     * render them exactly once — two `role="switch"` controls for one radio
     * fact is duplicated radio behaviour in the presentation and a duplicated
     * `aria-checked` pair for assistive tech. Defaults to `true`: the single
     * unsliced surface renders them exactly as before.
     */
    showRadioWideFacts?: boolean;
    /**
     * MOR-1068: the mirror of `showRadioWideFacts`. `false` renders the
     * radio-wide half ALONE, so a layout can place that row outside the
     * per-receiver strips (the dual-receiver cockpit's global zone) without
     * repeating the VFO tiles the strips already show. Defaults to `true`:
     * every unsliced caller renders exactly as before.
     */
    showVfoList?: boolean;
    /**
     * MOR-1068: accessible name for this surface's group. A cockpit mounts
     * three of these at once (one per receiver strip + the radio-wide row);
     * with one shared generic name assistive tech sees three identical
     * groups and cannot tell which receiver it is in. Defaults to the
     * generic catalog label, so single-surface callers are unchanged.
     */
    groupLabel?: string;
    /**
     * MOR-1256: forces every select control in this surface's VFO list
     * disabled, regardless of slot/active state — the strip-level
     * counterpart to the per-VFO `slot.kind === 'unknown'` gate below (same
     * `disabled` attribute on the same button; not a parallel mechanism). A
     * dual-receiver-cockpit strip whose receiver is structurally present but
     * OPERATIONALLY unavailable (`dual-rx-unavailable`) sets this so its
     * controls go inert without pretending the receiver does not exist
     * (MOR-977: absent only when structural, disabled when only operational
     * fails). Defaults to `false`: every existing caller — single/unsliced,
     * and an operationally-fine dual strip — is unchanged.
     */
    disabled?: boolean;
    /**
     * MOR-1342: the unsliced single composition mounts one surface for every
     * receiver, so the strip-level boolean above cannot name which receiver
     * failed. A receiver the predicate marks unavailable gets the same select
     * disable and the same reason; radio-wide controls stay live.
     */
    disabledForReceiver?: (receiver: ReceiverId) => boolean;
    /**
     * MOR-2509 review — capability gates for the SPLIT / dual-watch keys,
     * read off the radio caps BY THE CALLER (this surface stays
     * capability-blind, the `hasDualReceiver` precedent). `false` renders
     * no key at all, never a disabled one. Defaults keep every existing
     * caller rendering exactly as before.
     */
    hasSplit?: boolean;
    hasDualWatch?: boolean;
    /**
     * MOR-1421 — a PLAIN boolean, not a capability lookup: this surface stays
     * capability-blind by ADR (v3, MOR-1063), so the caller (`SemanticRadioSurfaces`,
     * which already holds `runtime.caps` for the AGC/NB display-metadata
     * precedent) decides and hands over the answer. `false` hides the
     * radio-wide active-receiver readout and the dual-watch toggle: on a
     * single-receiver radio "which receiver is active" has only one possible
     * answer and "dual watch" has nothing to watch, so the operator
     * preference is to hide both rather than show a permanent "MAIN" readout
     * or a permanently-disabled toggle. The split toggle is unaffected — split
     * is meaningful with one receiver. Defaults to `true`: every existing
     * caller (all of them dual-receiver-capable radios today) renders exactly
     * as before.
     */
    hasDualReceiver?: boolean;
    /**
     * MOR-1322 (S3b) — a per-digit tuning intent for ONE receiver's frequency.
     * The same command-bus path the legacy VfoHeader used
     * (`onMainFreqChange`/`onSubFreqChange`), so this is not a new key path and
     * carries no TX semantics (R9): it sets a receive/transmit FREQUENCY, it
     * never keys the transmitter. Omit it and the surface renders the plain
     * readout, exactly as before this slice.
     */
    onTuneFrequency?: (receiver: ReceiverId, frequencyHz: number) => void;
    /**
     * MOR-1441 — the pending (not-yet-confirmed) tuning target for a
     * receiver, keyed by `ReceiverId`. The caller (`SemanticRadioSurfaces`,
     * which already holds the command-bus for the MOR-1421 `hasDualReceiver`
     * precedent) computes this from the in-flight `set_freq` intent; this
     * surface stays command-bus-blind and only renders the plain value it is
     * handed. Absent (or missing that receiver's key) renders the plain
     * confirmed readout, exactly as before this prop existed.
     */
    pendingFrequencyHz?: Partial<Record<ReceiverId, number>>;
    /**
     * A dual-receiver cockpit passes its strip receiver so the root-level
     * addressed collection is partitioned across the two strip mounts. The
     * unsliced/default surface omits this prop and renders the collection
     * once; the radio-wide `showVfoList={false}` mount renders no rows.
     */
    indicatorReceiver?: ReceiverId;
    /**
     * MOR-2425 / T207 — a STOPGAP. `true` withholds the "Select VFO A /
     * Select VFO B" pair. It resolves which of a one-receiver radio's two VFO
     * POSITIONS is A and which is B: on a deck that gives each position its
     * own column that is a relation BETWEEN the columns, and drawn inside one
     * column it reads as that column's own control. The slot-stripped deck
     * sets this until the relation has a surface of its own (T183). Defaults
     * to `false`: every other caller renders exactly as before.
     */
    suppressIdentitySelectors?: boolean;
  /** MOR-5718: the state is one readout (`single`) and its provider still
   *  switches the radio's A/B selection -- the identity selectors render
   *  for that readout. False keeps the readout with no selector. */
  abSelectionOnReadout?: boolean;
    relativeVfoReadback?: boolean;
    /**
     * MOR-4565 — a PLAIN boolean, not a capability lookup (the
     * `hasDualReceiver` precedent: this surface stays capability-blind, so
     * the caller that holds `runtime.caps` decides). `true` when the live
     * link does not report a VFO change made on the radio's own front
     * panel (the Xiegu G7250 over LAN): the readout can then be a VFO the
     * radio has since left. The frequency readout and the VFO name carry
     * one tooltip saying so, and the A/B resolver keys state it ahead of
     * their own unknown-identity reason. A tooltip only: nothing here is
     * disabled, withheld or blocked by it. Defaults to `false`.
     */
    frontPanelVfoChangeUnreported?: boolean;
    /**
     * MOR-6727 — the last known A/B selection (`SemanticRadioSurfaces`
     * reads it off the kept `main.activeSlot`), or `null` while the
     * selection is truly unknown. A plain value, like
     * `frontPanelVfoChangeUnreported`: this surface stays blind and only
     * lights the remembered A/B key on a link that cannot re-read the
     * radio's own panel changes — the key keeps the link tooltip, never
     * a fresh claim. Every other link renders exactly as before.
     */
    retainedVfoSlot?: 'A' | 'B' | null;
    continuitySession?: MeterContinuitySession | null;
    frequencyLifetimeKey?: string;
    receiverInstruments?: ReceiverInstrumentHandles;
    /**
     * MOR-1321 (v3-rework slice S3a) — the VFO-scoped ACTIONS the legacy
     * `VfoOps` bridge carried and the semantic deck lost at MOR-1313: equalize
     * (copy one VFO onto the other) and swap.
     */
    onEqualizeVfos?: () => void;
    onSwapVfos?: () => void;
    onSelectMainReceiver?: () => void;
    onSelectSubReceiver?: () => void;
    /**
     * MOR-2509 bridge radio functions — the same intents the TX panel's
     * TUNER/VOX controls and the dial-lock key dispatch (`set_tuner_status`,
     * `set_vox`, `set_dial_lock`); the facts themselves always come from the
     * view model (`radioWideIndicators.atu`/`dialLock`, `txAux.vox`), so
     * both control points read one state. Optional: absent callbacks leave
     * the keys present but not operational.
     */
    onToggleTuner?: () => void;
    onToggleVox?: () => void;
    onToggleDialLock?: () => void;
    operationInput?: VfoOperationProjectionInput;
    operationControls?: Snippet<[vfoMemory: Snippet | undefined]>;
    /**
     * MOR-2662 (owner ruling 2026-09-26): the PHONE's one-tile presentation.
     * `'active'` renders only the ACTIVE VFO's tile — the active receiver's
     * active slot — in this surface's semantic VFO list; switching stays in
     * the controls that survive it (the receiver choice, swap/equalize, and
     * the A/B identity selectors for relative slots). Defaults to `'all'`:
     * every existing caller renders the full list, byte-for-byte as before.
     */
    vfoTiles?: 'all' | 'active';
  }

  let {
    viewModel, appearance = 'semantic', receiveBandSegments,
    onSelectVfo,
    onOpenFrequencyEntry,
    onToggleSplit,
    onToggleDualWatch,
    selectionPoolSize,
    showRadioWideFacts = true,
    showVfoList = true,
    groupLabel,
    disabled = false,
    disabledForReceiver,
    hasSplit = true,
    hasDualWatch = true,
    hasDualReceiver = true,
    onTuneFrequency,
    pendingFrequencyHz,
    indicatorReceiver,
    suppressIdentitySelectors = false,
    abSelectionOnReadout = false,
    relativeVfoReadback = false,
    frontPanelVfoChangeUnreported = false,
    retainedVfoSlot = null,
    continuitySession,
    frequencyLifetimeKey,
    receiverInstruments,
    onEqualizeVfos,
    onSwapVfos,
    onSelectMainReceiver,
    onSelectSubReceiver,
    onToggleTuner,
    onToggleVox,
    onToggleDialLock,
    operationInput,
    operationControls,
    vfoTiles = 'all',
  }: Props = $props();

  /**
   * MOR-1321 — the STRUCTURAL half of the MOR-977 gate for everything below,
   * and the same pool `isSelectable` reads: with one VFO there is nothing to
   * equalize onto, swap with, or split against, so the ops row and the RX/TX
   * digest are ABSENT rather than present-and-inert. `selectionPoolSize` keeps
   * a per-receiver slice reading the whole radio (MOR-1067), exactly as it does
   * for tile selection.
   */
  let vfoPool = $derived(selectionPoolSize ?? viewModel.vfos.length);
  let hasVfoPair = $derived(vfoPool > 1);
  let relativeIdentityUnknown = $derived(viewModel.vfos.some((vfo) => vfo.slot.kind === 'relative'));
  let knownPairSelectors = $derived(relativeVfoReadback && !relativeIdentityUnknown
    && viewModel.vfos.filter((vfo) => vfo.slot.kind === 'slotted').length === 2
    && (vfoTiles === 'active' || appearance === 'sdr'));
  // MOR-5718: a `single` state keeps ONE receiver-level readout, and when
  // its provider still switches A/B (`abSelectionOnReadout`, the `vfo` tag)
  // the selectors address that readout's receiver. A daemon without the
  // tag shows the readout with no selector.
  let relativeReceiver = $derived(
    viewModel.vfos.find((vfo) => vfo.slot.kind === 'relative')?.receiver
      ?? (abSelectionOnReadout || knownPairSelectors
        ? viewModel.vfos.find((vfo) => vfo.receiver === 'MAIN')?.receiver ?? null
        : null),
  );
  let relativeSelectionPending = $state(false);
  const relativeSelectionHelp = 'Current A/B identity is unknown. Selecting this VFO will change the radio selection and establish identity.';
  const ABSOLUTE_SELECT_IDS = ['A', 'B'] as const;
  /**
   * MOR-4565 — the ONE localized sentence for a link that does not report a
   * VFO change made on the radio, or `undefined` on every other link. It is
   * the `title` of the frequency readout and of the VFO name, and the A/B
   * resolver keys state it ahead of `relativeSelectionHelp`: a link that
   * cannot follow the panel makes "select this VFO" a claim about the radio
   * the operator should check first.
   */
  let linkReason = $derived(
    frontPanelVfoChangeUnreported ? t('core.vfo.link.vfoChangeUnreported') : undefined,
  );
  /**
   * MOR-6727 — the key the kept selection lights. The link flag gates it:
   * a re-readable link proves its selection live instead of lighting a
   * memory, so every other radio renders exactly as before.
   */
  let retainedKey = $derived(
    frontPanelVfoChangeUnreported ? retainedVfoSlot : null,
  );

  /** MOR-1481: this instance's id prefix for disabled-reason
   *  `aria-describedby` targets (mirrors `TxAuxSurface`'s `reasonIdPrefix`). */
  const reasonIdPrefix = `vfo-reason-${++sequence}`;
  /** `aria-describedby` needs an id to point at; `undefined` omits the
   *  attribute exactly when there is no reason — same convention as
   *  `TxAuxSurface`'s `reasonIdOf`. */
  function reasonId(suffix: string, text: string | undefined): string | undefined {
    return text !== undefined ? `${reasonIdPrefix}-${suffix}` : undefined;
  }

  /**
   * MOR-1481 — the operator-facing reason a per-tile select control is
   * disabled. `selectDisabled` (computed per-tile below) combines two
   * independent gates, and this mirrors them in the same priority: THIS
   * VFO's own slot identity never resolved (the more specific claim — the
   * A/B resolver buttons only apply while every VFO reads `relative`, not
   * this case) beats the MOR-1256 strip-level `disabled` prop (the receiver
   * itself is operationally unavailable).
   */
  function receiverSelectDisabled(vfo: VfoViewModel): boolean {
    return disabled || disabledForReceiver?.(vfo.receiver) === true;
  }

  function selectReasonText(vfo: VfoViewModel): string | undefined {
    if (vfo.slot.kind === 'unknown') return t('core.vfo.select.unknownSlotReason');
    if (receiverSelectDisabled(vfo)) return t('core.vfo.select.receiverUnavailableReason');
    return undefined;
  }

  /** MOR-1481 rework (R2): this is the OPS ROW's own reason — no button here
   *  "selects a VFO" (that is what `relativeSelectionHelp` describes, and it
   *  is correct on the Select VFO A/B resolver buttons below, which DO). On
   *  equalize/swap the operator has not selected anything; the honest claim
   *  is that identity itself is unresolved, so this draws from its own catalog
   *  key instead of reusing the resolver buttons' English-only literal. */
  function identityOnlyReasonText(): string | undefined {
    return relativeIdentityUnknown ? t('core.vfo.ops.identityUnknownReason') : undefined;
  }

  /**
   * MOR-4565 — the Standard header's own reason (`VfoPanel` draws
   * `headerReason ?? linkReason`). The resolver keys' order: a header that
   * cannot be selected (an unknown slot) keeps its reason, while the
   * identity-unknown reason gives way to the link's sentence, the more
   * useful claim on a link that cannot follow the radio.
   */
  function panelHeaderReason(fixed: VfoViewModel | undefined): string | undefined {
    if (fixed?.slot.kind === 'unknown') return selectReasonText(fixed);
    if (fixed?.slot.kind === 'relative' && linkReason === undefined) {
      return identityOnlyReasonText();
    }
    return undefined;
  }

  function localVfoOperationInput(): VfoOperationProjectionInput {
    return {
      hasVfoPair,
      hasDualReceiver,
      hasSplit,
      hasDualWatch,
      relativeIdentityUnknown,
      activeReceiver: viewModel.activeReceiver,
      split: viewModel.split,
      dualWatch: viewModel.dualWatch,
      actions: viewModel.radioWideIndicators?.actions,
      radioFunctions: {
        tuner: viewModel.radioWideIndicators?.atu,
        vox: viewModel.txAux?.vox,
        dialLock: viewModel.radioWideIndicators?.dialLock,
        // MOR-5872: the V/M key's fact is built from the
        // `select_tuning_source` capability and the reported tuning source.
        // This surface is capability-blind and the source is no view-model
        // field, so the fact arrives only through `operationInput`, from
        // the caller that holds both.
        vfoMemory: undefined,
        onToggleTuner,
        onToggleVox,
        onToggleDialLock,
        onToggleVfoMemory: undefined,
      },
      callbacks: {
        onToggleSplit,
        onToggleDualWatch,
        onSelectMainReceiver,
        onSelectSubReceiver,
        onEqualizeVfos,
        onSwapVfos,
      },
      reasons: {
        receiverUnavailable: t('core.vfo.select.receiverUnavailableReason'),
        identityUnknown: t('core.vfo.ops.identityUnknownReason'),
        splitUnknown: t('core.vfo.split.unknownReason'),
        dualWatchUnknown: t('core.vfo.dualWatch.unknownReason'),
      },
    };
  }

  const currentVfoOperationInput = (): VfoOperationProjectionInput =>
    operationInput ?? localVfoOperationInput();
  let vfoOperations = $derived(projectVfoOperations(currentVfoOperationInput()));

  function slotKey(slot: VfoSlot): string {
    if (slot.kind === 'slotted') return slot.id;
    if (slot.kind === 'relative') return slot.role;
    return slot.kind;
  }

  /**
   * MOR-2656 — every catalog's active-role word, BUILT from the catalogs
   * (never a literal), so a translation that grows longer than the shipped
   * three lands in the measurement the day it ships. The reservation below
   * must cover the widest of them.
   */
  const ACTIVE_ROLE_KEY = 'core.vfo.role.active';
  const ACTIVE_ROLE_CATALOGS: readonly Record<string, unknown>[] = [enUS, jaJP, ruRU];

  function roleLabel(vfo: VfoViewModel): string {
    const { slot } = vfo;
    if (slot.kind === 'slotted') return `${vfo.receiver} ${slot.id}`;
    // MOR-2656 (owner ruling 2026-09-26): on a radio that reports only
    // "selected / unselected" (the `relative` kind) the active tile shows the
    // ONE localized active word through the catalogs; the other tile has no
    // role word at all, only the empty reserved plaque. No English literal.
    if (slot.kind === 'relative') {
      return slot.role === 'selected' ? t(ACTIVE_ROLE_KEY) : '';
    }
    if (slot.kind === 'unknown') return vfo.receiver;
    return vfo.receiver;
  }

  // Owner ruling 2026-09-21, narrowed 2026-09-27 (MOR-2656): ONE width for
  // the plaque in every state, measured once off screen in the plaque's own
  // font (MOR-2655) at the widest text roleLabel can emit — the SLOTTED
  // forms, the unread bare receiver name, and the active-role word from
  // EVERY shipped catalog, so a locale switch can no more move the layout
  // than a first reading can. The inactive relative tile renders '' inside
  // the same reserved plaque; that is the "no role word" half of the
  // ruling, not a missing reservation.
  const ROLE_TEXTS = [
    'MAIN', 'SUB', 'MAIN A', 'MAIN B', 'SUB A', 'SUB B',
    ...ACTIVE_ROLE_CATALOGS.map((catalog) => String(catalog[ACTIVE_ROLE_KEY] ?? '')).filter(Boolean),
  ];
  let roleMeasure: HTMLSpanElement | undefined = $state();
  let roleWidth = $state('0px');
  $effect(() => {
    const node = roleMeasure;
    if (!node) return;
    const widest = Math.max(...ROLE_TEXTS.map((text) => {
      node.textContent = text;
      return node.getBoundingClientRect().width;
    }));
    // The measure node is aria-hidden and must stay empty (DualReceiverCockpit
    // pins a degraded view with no stray receiver string in textContent).
    node.textContent = '';
    roleWidth = `${Math.ceil(widest)}px`;
  });

  // MOR-6630: the panel header label's place is reserved in characters, never
  // measured (that raced the webfont); only a surface that can sit in the
  // unknown-A/B state reserves it, from what the CURRENT locale can show.
  let panelLabelWidth = $derived.by(() => {
    if (!relativeVfoReadback && !relativeIdentityUnknown) return undefined;
    const chars = Math.max([...'MAIN A'].length, [...t(ACTIVE_ROLE_KEY)].length);
    return `calc(${chars}ch + ${chars} * 0.1em)`;
  });

  /**
   * MOR-1482 — the ONE stable frequency format this surface's own fallback
   * uses: the same dot-grouped digit convention `FrequencyDisplayInteractive`
   * renders for the tunable/active tile, built from the SAME shared utility
   * (`frequency-tuning.ts`) so the two can never drift apart. Previously this
   * emitted a decimal-MHz string (`14.332000 MHz`) that matched neither the
   * active tile's dot convention nor (when a design language is active — the
   * WORKSPACE DEFAULT, see `DEFAULT_WORKSPACE.designLanguage`) the language's
   * own thin-space-grouped text: two mismatched formats on the same slot,
   * flipping between them as the design-language activation effect raced this
   * surface's own render. `null` renders nothing (MOR-2655): an unread value
   * is an empty, unlit box, never a dash or a differently-formatted number.
   */
  function formatFrequency(hz: number | null): string {
    if (hz === null) return '';
    const { mhz, khz, hz: hzGroup } = groupDigitsForDisplay(splitFrequencyToDigits(hz));
    return [mhz, khz, hzGroup].map((group) => group.map((d) => d.char).join('')).join('.');
  }

  /**
   * MOR-1275: the active design language's `frequencyDisplay` renderer, given
   * the ONE fact it is entitled to — this tile's own frequency, already a prop.
   * `null` whenever no language is active or none declares that renderer.
   *
   * MOR-1482 (owner ruling, session 19) — only `.attributes` (the region
   * claim, spread onto `.vfo-freq` below) is read from this call's result
   * now; `.text` is deliberately NOT consumed anywhere in production (see the
   * doc note on `RendererDisplay.text` in `design-language-renderers.ts`). A
   * language's `frequencyDisplay` grammar is hero-scale — studioline's
   * thin-space-grouped ranked digits, fieldline's ungrouped run — and
   * flattened to a plain string at this tile's small font size it loses the
   * ranking/geometry that grammar depends on to read as anything but an
   * unformatted digit string, which is worse than the plain fallback it
   * displaced. The verifier caught this live: studioline is
   * `DEFAULT_WORKSPACE.designLanguage` and is declared compatible with the
   * shipped `desktop-v2` skin, so this was not a rare state — it was the
   * out-of-the-box tile text on the live bench.
   */
  function frequencyDisplay(vfo: VfoViewModel): ReturnType<typeof renderSlot> {
    return renderSlot('frequencyDisplay', { frequencyHz: observationValue(vfo.display?.frequencyHz, vfo.frequencyHz) });
  }

  /**
   * MOR-2509 — the panel's MODE/FIL tri-state: known text, null for unread
   * (the panel draws the dim label), undefined for structurally unsupported
   * (the panel keeps the slot and draws no chip). Both carriers of
   * "unsupported" — the observation's own state and the modeFilter group's
   * structural flag — collapse into the one undefined answer here.
   * MOR-2688 S4c: the value-or-strict rule is `observationValue` (
   * `primitives/reading-text.ts`).
   *
   * MOR-5718 — only the FILTER chip passes the group's flag. The MODE chip
   * passes `undefined` for it and follows its observation alone: the group's
   * `currentMode` flag says whether a mode can be CHOSEN (`caps.modes`
   * non-empty), not whether one is read, and a provider that reports the
   * mode the radio is on without declaring a choice set (an external
   * rigctld) must still show the reading. A filter index with no declared
   * filter set is not a reading this panel names, so the filter keeps the
   * flag.
   */
  function displayModeOrFilter(
    vfo: VfoViewModel | undefined,
    observation: DisplayObservation<string> | undefined,
    strict: string | null,
    structural: TxAuxField<unknown> | undefined,
  ): string | null | undefined {
    if (vfo === undefined) return null;
    if (observation?.state === 'unsupported') return undefined;
    if (structural !== undefined && !structural.availability.structural) return undefined;
    return observationValue(observation, strict);
  }

  /**
   * MOR-6727 — whether the unknown-identity pair's second record has
   * anything the compact row would paint: a frequency, a name, or a
   * mode/filter reading. Decided from the view model alone — never the
   * radio model. An empty record gets no column at all (no empty block;
   * the active card and the bridge use the header width); a record with
   * something keeps the compact row at a compact width.
   */
  function compactSecondHasContent(record: VfoViewModel): boolean {
    if (observationValue(record.display?.frequencyHz, record.frequencyHz) !== null) return true;
    if (roleLabel(record) !== '') return true;
    for (const text of [
      displayModeOrFilter(record, record.display?.mode, record.mode ?? null, undefined),
      displayModeOrFilter(record, record.display?.filter, record.filter ?? null,
        viewModel.modeFilter?.currentFilter),
    ]) {
      if (text !== null && text !== undefined && text !== '') return true;
    }
    return false;
  }

  function hasDigitReadout(vfo: VfoViewModel): boolean {
    if (receiverInstruments !== undefined) return vfo.isActiveSlot
      && (vfo.receiver === 'MAIN' || receiverInstruments.subFrequency !== undefined);
    return vfo.isActiveSlot && onTuneFrequency !== undefined
      && (vfo.frequencyHz !== null || vfo.display !== undefined);
  }

  function hasTunableFrequency(vfo: VfoViewModel): boolean {
    if (receiverInstruments !== undefined) return vfo.isActiveSlot
      && receiverInstruments.frequencyTunable(vfo.receiver)
      && (vfo.receiver === 'MAIN' || receiverInstruments.subFrequency !== undefined);
    return vfo.isActiveSlot && vfo.frequencyHz !== null && onTuneFrequency !== undefined;
  }

  function readoutDisabled(vfo: VfoViewModel): boolean {
    // MOR-2425/R29+R40: a HELD frequency stays tunable. Freshness alone no
    // longer locks the readout; a display carrying no value still does.
    return disabled || !hasTunableFrequency(vfo)
      || (vfo.display !== undefined
        && vfo.display.frequencyHz.state !== 'current'
        && vfo.display.frequencyHz.state !== 'stale');
  }

  function tuneFrequency(vfo: VfoViewModel, frequencyHz: number): void {
    if (disabled || vfo.frequencyHz === null || !vfo.isActiveSlot) return;
    onTuneFrequency?.(vfo.receiver, frequencyHz);
  }

  /**
   * MOR-1331 — the digit widget's clamp at this seam. `adjustFreqByDigit`
   * already clamps every wheel/arrow step, but this surface passed none of
   * the band facts it owns, so the dead `0 … 999 MHz` defaults clamped
   * nothing a real radio can reach. The band envelope is a plain readout
   * bound, not a TX gate (fail-open past the edge stays radio-protected +
   * txPermit fail-closed): unknown/absent/half-known bounds keep the legacy
   * wide-open clamp exactly.
   */
  function tuneBounds(): { minFreq: number; maxFreq: number } | undefined {
    const minHz = viewModel.band?.tuneMinHz;
    const maxHz = viewModel.band?.tuneMaxHz;
    if (minHz == null || maxHz == null || !Number.isFinite(minHz) || !Number.isFinite(maxHz)) {
      return undefined;
    }
    return { minFreq: minHz, maxFreq: maxHz };
  }

  function isSelectable(vfo: VfoViewModel): boolean {
    return hasVfoPair && vfo.slot.kind !== 'relative'
      && (!vfo.isActive || (relativeVfoReadback && vfo.slot.kind === 'slotted'));
  }

  function selectVfo(vfo: VfoViewModel): void {
    if (!isSelectable(vfo) || vfo.slot.kind === 'unknown' || receiverSelectDisabled(vfo)) return;
    onSelectVfo?.({ receiver: vfo.receiver, slot: vfo.slot });
  }

  function selectAbsoluteSlot(id: 'A' | 'B'): void {
    if (disabled || relativeSelectionPending || relativeReceiver === null) return;
    if (knownPairSelectors) {
      const vfo = viewModel.vfos.find((item) => item.receiver === relativeReceiver
        && item.slot.kind === 'slotted' && item.slot.id === id);
      if (vfo) selectVfo(vfo);
      return;
    }
    relativeSelectionPending = true;
    onSelectVfo?.({ receiver: relativeReceiver, slot: { kind: 'slotted', id } });
    window.setTimeout(() => { relativeSelectionPending = false; }, 2500);
  }

  function handleOperationIntent(intent: VfoOperationIntent): void {
    invokeVfoOperation(currentVfoOperationInput, intent);
  }

  /**
   * MOR-1321 row 20 — the legacy bridge's `RX <freq> TX <freq>` digest, restated
   * on facts. RX is the ACTIVE VFO (what the operator is listening to); TX comes
   * from the radio-wide `txTarget`, which carries its OWN frequency and is the
   * same derivation the App TX authority uses — so the digest can never disagree
   * with the per-tile TX-target badge. Either side reads `null` — rendered
   * empty by `formatFrequency` since MOR-2655 (no dash either) — when its fact
   * is unobserved; neither is ever defaulted to the other's value, which is
   * precisely what a split digest must not do.
   *
   * MOR-1482 disclosure: this digest has always called the SAME
   * `formatFrequency` the tile readout uses (no design-language involvement
   * here — this row is plain text, not a `.vfo-freq` region), so MOR-1482's
   * dot-grouped rewrite of that function changed this row's text too
   * (`RX 14.332000 MHz` → `RX 14.332.000`). Kept as-is rather than restoring
   * a unit suffix: the catalog string (`core.vfo.splitDigest.rx` =
   * `"RX {frequency}"`) never carried a unit itself — "MHz" was only ever a
   * side effect of the old `formatFrequency` — and re-introducing one here
   * would recreate the exact two-formats-on-one-radio inconsistency this
   * ticket exists to remove. The dot-grouped convention (like a ham-radio
   * frequency dial) carries no unit by design; this digest now reads
   * identically to every VFO tile on the same surface.
   */
  let rxFrequencyHz = $derived(viewModel.vfos.find((vfo) => vfo.isActive)?.frequencyHz ?? null);
  let txFrequencyHz = $derived(
    viewModel.txTarget.status === 'known' ? viewModel.txTarget.frequencyHz : null,
  );
  function instrumentSlot(receiver: ReceiverId): string {
    const slot = viewModel.vfos.find((vfo) => vfo.receiver === receiver && vfo.isActiveSlot)?.slot;
    return slot?.kind === 'slotted' ? slot.id : '—';
  }
  let instrumentReceivers = $derived([...new Set(viewModel.vfos.map((vfo) => vfo.receiver))]);
  let standardPair = $derived.by(() => {
    if (appearance !== 'standard' || instrumentReceivers.length !== 1) return null;
    const receiver = instrumentReceivers[0];
    const records = viewModel.vfos.filter((vfo) => vfo.receiver === receiver);
    const a = records.find((vfo) => vfo.slot.kind === 'slotted' && vfo.slot.id === 'A');
    const b = records.find((vfo) => vfo.slot.kind === 'slotted' && vfo.slot.id === 'B');
    if (records.length !== 2) return null;
    return a && b
      ? { receiver, left: a, right: b, absolute: true }
      : { receiver, left: records[0], right: records[1], absolute: false };
  });
  let receiverIndicators = $derived(
    (viewModel.receiverIndicators ?? []).filter(
      (indicator) => indicatorReceiver === undefined || indicator.receiver === indicatorReceiver,
    ),
  );

  /**
   * MOR-2662 — the list this surface's semantic `.vfo-list` renders.
   * `'active'` (the phone) keeps exactly ONE tile: the active VFO's. The
   * startup window — no active receiver observed yet, so NO VFO carries
   * `isActive` — falls back to MAIN's active slot (the same receiver the
   * phone's own header already defaults to), so the tile's slot stays
   * reserved and unlit rather than the whole tile vanishing; a receiver
   * whose slot view was never seen keeps its one unknown-slot position.
   * Never a second tile in any state.
   */
  let listVfos = $derived.by(() => {
    if (vfoTiles !== 'active') return viewModel.vfos;
    const active = viewModel.vfos.filter((vfo) => vfo.isActive);
    if (active.length > 0) return active;
    const mainActiveSlot = viewModel.vfos.filter(
      (vfo) => vfo.receiver === 'MAIN' && vfo.isActiveSlot,
    );
    if (mainActiveSlot.length > 0) return mainActiveSlot;
    return viewModel.vfos.filter((vfo) => vfo.receiver === 'MAIN').slice(0, 1);
  });

  /**
   * MOR-2509 slice 2 — the panel screen's chips, projected from the same
   * facts the old flat badge list read. Every slot keeps its place unlit
   * with its own label when a reading is unknown, and a structurally absent
   * field contributes no element at all. Radio-wide facts follow the rule
   * the flat badges already had: ANT on the active receiver's panel (the
   * view model's antenna is radio-wide), RIT/XIT/SPLIT on the active-slot
   * panel.
   */
  function standardPanelSections(
    indicator: ReceiverIndicatorViewModel | undefined,
    vfo: VfoViewModel | undefined,
    receiver: ReceiverId,
  ): VfoPanelSections {
    const sections: VfoPanelSections = {
      tray: {}, annunciators: [], dsp: [], under: {},
      tx: { lit: false, state: 'unknown' },
    };
    const wide = viewModel.radioWideIndicators;
    const rfState = wide?.rfState;
    sections.tx = {
      lit: vfo?.isTxTarget === true && viewModel.txTarget.status === 'known' && rfState === 'transmitting',
      state: rfState ?? 'unknown',
    };

    // MOR-2526 (owner ruling 2026-09-22): the tray band is THIS panel's
    // receiver's own reading — `receiverBands` derives each entry from its
    // own receiver's frequency, so the inactive panel shows its band too.
    // MOR-4711: on a slotted A/B pair both panels are ONE receiver, and the
    // receiver entry describes its ACTIVE slot — so the panel prefers its
    // own VFO's band reading (`VfoViewModel.band`, same derivation) and
    // falls back to the receiver entry only without a dominant VFO.
    // An unread frequency keeps the unlit BAND label in place; the inactive
    // panel's dim treatment is the one `.panel:not(.active)` already applies.
    const bandField = vfo?.band
      ?? viewModel.band?.receiverBands[receiver === 'MAIN' ? 'main' : 'sub'];
    if (bandField?.availability.structural) {
      const reading = bandField.reading;
      const profileBand = reading.status === 'known' ? reading.value : null;
      const hz = vfo?.frequencyHz;
      const label = bandField.availability.operational && hz != null && hz > 0 && receiveBandSegments
        ? receiveBandLabel(hz, profileBand, receiveBandSegments)
        : profileBand?.toUpperCase();
      sections.tray.band = {
        key: 'band',
        text: label ?? 'BAND',
        lit: bandField.availability.operational && label !== undefined,
        state: label === undefined ? 'unknown' : 'known',
      };
    }
    // Owner ruling 2026-09-21: single-port radios draw no ANT tab at all —
    // the antenna group's port count (absent group = one port or fewer) is
    // the one existing count.
    if (wide?.antenna.availability.structural && (viewModel.antenna?.antennaCount ?? 0) > 1
      && viewModel.activeReceiver.status === 'known'
      && viewModel.activeReceiver.receiver === receiver && vfo?.isActiveSlot) {
      const reading = wide.antenna.reading;
      sections.tray.ant = {
        key: 'ant',
        text: reading.status === 'known' ? `ANT ${reading.value}` : 'ANT',
        lit: reading.status === 'known',
        state: reading.status,
      };
    }
    // MOR-5759: the memory channel is a radio-wide fact behind the one show
    // rule (`slotMemoryTag`) — the sub receiver and the inactive slot of an
    // A/B pair show nothing.
    const memoryTag = slotMemoryTag(viewModel, receiver, vfo);
    if (memoryTag) {
      sections.tray.mem = { key: 'mem', lit: true, state: 'known', memoryTag };
    }
    if (indicator?.bandwidthHz.availability.structural) {
      // MOR-4711: the receiver's `filterWidth` leaf describes its ACTIVE
      // slot. A panel drawing another slot of the same receiver must not
      // repeat that width as its own; no per-slot width is observable, so
      // the tab keeps its reserved slot unlit (MOR-988: unknown, never a
      // borrowed value). Unslotted receivers and the active slot itself
      // read the leaf as before.
      const ownWidth = vfo === undefined || vfo.isActiveSlot;
      const reading = indicator.bandwidthHz.reading;
      const known = ownWidth && reading.status === 'known' && Number.isFinite(reading.value);
      sections.tray.bw = {
        key: 'bw',
        text: known && reading.status === 'known' ? `BW ${reading.value}` : 'BW',
        lit: known,
        state: ownWidth ? reading.status : 'unknown',
      };
    }

    if (indicator) {
      if (indicator.agcMode.availability.structural) {
        const reading = indicator.agcMode.reading;
        sections.annunciators.push({
          key: 'agc', group: 'agc', family: 'amber',
          text: reading.status === 'known' ? `AGC ${String(reading.value)}` : 'AGC',
          lit: reading.status === 'known',
        });
      }
      const frontLamp = (key: string, text: string, lit: boolean) => {
        sections.annunciators.push({ key, group: 'front', family: 'red', text, lit });
      };
      const levelLamp = (key: string, label: string, field: ReceiverIndicatorViewModel['preamp']) => {
        if (!field.availability.structural) return;
        const reading = field.reading;
        if (reading.status === 'known' && reading.value > 0) {
          frontLamp(key, `${label} ${reading.value}`, true);
        } else {
          frontLamp(key, label, false);
        }
      };
      levelLamp('preamp', 'P.AMP', indicator.preamp);
      levelLamp('att', 'ATT', indicator.attenuator);
      const frontToggle = (key: string, field: ReceiverIndicatorViewModel['ipPlus']) => {
        if (!field.availability.structural) return;
        const value = readingValue(field);
        sections.annunciators.push({
          key, group: 'front', family: 'red',
          text: key === 'ip-plus' ? 'IP+' : 'DIGI-SEL', lit: value === true,
        });
      };
      frontToggle('ip-plus', indicator.ipPlus);
      frontToggle('digi-sel', indicator.digiSel);
      if (indicator.rfGain.availability.structural && indicator.rfGain.display?.state !== 'unsupported') {
        const shown = observationValue(indicator.rfGain.display, readingValue(indicator.rfGain));
        // Owner ruling 2026-09-23: RFG appears only while RF gain is REDUCED.
        // Coordinator decision, same day: "reduced" is what the operator
        // reads — the formatted percentage, the rounding `formatKnownLevel`
        // applies — so a raw 254 of 255, strictly below 1 yet displaying as
        // 100%, shows nothing. At a displayed 100%, and while the reading is
        // unknown, the lamp keeps its fixed slot with no text at all; the
        // deck reserves the width by chip key, so nothing moves.
        const reduced = shown !== null
          && levelFormatsBelowMax(shown, RF_FRONT_END_LEVELS[0][2], RF_FRONT_END_LEVELS[0][3]);
        sections.annunciators.push({
          key: 'rfg', group: 'rfg', family: 'brown',
          text: reduced
            ? `RFG ${formatKnownLevel(shown, RF_FRONT_END_LEVELS[0][2], RF_FRONT_END_LEVELS[0][3])}`
            : '',
          lit: reduced,
        });
      }
      // The SQL tag: the receiver's own squelch level, shown on every band
      // while it is above 0 (closed or partly closed). Fully open and unread
      // keep the slot with no text, like RFG, so nothing moves.
      if (indicator.squelch?.availability.structural) {
        const text = readingText(indicator.squelch, (level) => (level > 0 ? 'SQL' : ''));
        sections.annunciators.push({
          key: 'sql', group: 'rfg', family: 'amber', text, lit: text !== '',
        });
      }

      // DSP levels come from the radio-wide dsp group and follow the gate
      // below: their text shows on the panel whose VFO is its receiver's
      // active slot; every other panel stays lit/unlit without a number.
      const levelSuffix = (field: DspField<number> | undefined): string =>
        vfo?.isActiveSlot && field?.availability.structural && field.reading.status === 'known'
          ? ` ${field.reading.value}` : '';
      const dspToggle = (
        key: 'nb' | 'nr',
        field: ReceiverIndicatorViewModel['nbActive'],
        level: DspField<number> | undefined,
      ) => {
        if (!field.availability.structural) return;
        const value = readingValue(field);
        sections.dsp.push({
          key, text: value === true ? `${key.toUpperCase()}${levelSuffix(level)}` : key.toUpperCase(),
          lit: value === true,
        });
      };
      dspToggle('nb', indicator.nbActive, viewModel.dsp?.nbLevel);
      dspToggle('nr', indicator.nrActive, viewModel.dsp?.nrLevel);
      if (indicator.notchMode.availability.structural) {
        const value = readingValue(indicator.notchMode);
        const text = value === 'auto' ? 'NOTCH A' : value === 'manual' ? 'NOTCH M' : 'NOTCH';
        sections.dsp.push({ key: 'notch', text, lit: value === 'auto' || value === 'manual' });
      }
    }

    if (viewModel.activeReceiver.status === 'known'
      && viewModel.activeReceiver.receiver === receiver && vfo?.isActiveSlot && wide) {
      const offsetChip = (key: 'rit' | 'xit') => {
        const activeField = key === 'rit' ? wide.ritActive : wide.xitActive;
        const offsetField = key === 'rit' ? wide.ritOffset : wide.xitOffset;
        if (!activeField.availability.structural && !offsetField.availability.structural) return;
        const active = readingValue(activeField);
        const offset = readingValue(offsetField);
        const lit = active === true && offset !== null;
        sections.under[key] = {
          key,
          text: lit ? `${key.toUpperCase()} ${formatRitOffset(offset)}` : key.toUpperCase(),
          lit,
          state: active === null || (active === true && offset === null) ? 'unknown' : active ? 'on' : 'off',
        };
      };
      offsetChip('rit');
      offsetChip('xit');
    }
    if (viewModel.activeReceiver.status === 'known'
      && viewModel.activeReceiver.receiver === receiver && vfo?.isActiveSlot && hasVfoPair) {
      sections.under.split = {
        key: 'split',
        text: 'SPLIT',
        lit: viewModel.split.status === 'known' && viewModel.split.value,
        state: viewModel.split.status === 'known' ? (viewModel.split.value ? 'on' : 'off') : 'unknown',
      };
    }
    return sections;
  }

</script>

<div class="vfo-surface" role="group" aria-label={groupLabel ?? t('core.vfo.groupLabel')} data-testid="vfo-surface" data-vfo-appearance={appearance} style:--vfo-role-width={roleWidth} style:--vfo-panel-label-width={panelLabelWidth}>
  <span class="vfo-role-measure" bind:this={roleMeasure} aria-hidden="true"></span>
  {#snippet activeReceiverStatus()}
  {#if showRadioWideFacts && hasDualReceiver}
    <p
      class="active-receiver"
      class:active-receiver-unlit={viewModel.activeReceiver.status !== 'known'}
      data-testid="vfo-active-receiver"
      data-active-receiver={viewModel.activeReceiver.status === 'known'
        ? viewModel.activeReceiver.receiver
        : 'unknown'}
    >
      {t('core.vfo.activeReceiver.label')}<span class="active-receiver-value">{viewModel.activeReceiver.status === 'known' ? viewModel.activeReceiver.receiver : ''}</span>
    </p>
  {/if}
  {/snippet}
  {#if appearance === 'semantic'}{@render activeReceiverStatus()}{/if}

  {#snippet vfoTile(vfo: VfoViewModel, i: number)}
      {@const selectable = !knownPairSelectors && isSelectable(vfo)}
      {@const selectDisabled = selectable && (vfo.slot.kind === 'unknown' || receiverSelectDisabled(vfo))}
      {@const freq = frequencyDisplay(vfo)}
      {@const pendingHz = pendingFrequencyHz?.[vfo.receiver] ?? null}
      {@const displayHz = observationValue(vfo.display?.frequencyHz, vfo.frequencyHz)}
      {@const displayMode = observationValue(vfo.display?.mode, vfo.mode)}
      {@const displayFilter = observationValue(vfo.display?.filter, vfo.filter)}
      {@const memoryTag = slotMemoryTag(viewModel, vfo.receiver, vfo)}
      {#snippet hostedFrequency()}
        {#if vfo.receiver === 'MAIN'}
          {@render receiverInstruments!.mainFrequency({ compact: appearance === 'semantic', vfoFreqHook: false })}
        {:else if receiverInstruments!.subFrequency}
          {@render receiverInstruments!.subFrequency({ compact: appearance === 'semantic', vfoFreqHook: false })}
        {/if}
      {/snippet}
      <div
        class="vfo-tile"
        class:is-active={vfo.isActive}
        class:is-selected-slot={vfo.isSelectedSlot === true}
        class:secondary-slot={appearance !== 'semantic' && !vfo.isActiveSlot
          && viewModel.vfos.filter((item) => item.receiver === vfo.receiver).length > 1}
        data-vfo-tile
        data-vfo-receiver={vfo.receiver}
        data-vfo-slot={slotKey(vfo.slot)}
        data-vfo-active={vfo.isActive}
        data-vfo-active-slot={vfo.isActiveSlot}
        data-vfo-selected-slot={vfo.isSelectedSlot === true}
        data-vfo-tx-target={vfo.isTxTarget}
      >
        <span
          class="vfo-role"
          class:vfo-role-unlit={vfo.slot.kind === 'unknown'}
          style:min-width="var(--vfo-role-width)"
          title={linkReason}
        >{roleLabel(vfo)}</span>
        <span
          class="vfo-freq" class:display-unknown={displayHz === null && pendingHz === null}
          class:vfo-freq-unlit={!hasDigitReadout(vfo) && displayHz === null}
          {...(appearance === 'semantic' ? freq?.attributes ?? {} : {})}
          title={linkReason}
          data-vfo-freq
          data-freq-tunable={!readoutDisabled(vfo)}
          data-display-state={vfo.display?.frequencyHz.state}
          aria-disabled={hasDigitReadout(vfo) && readoutDisabled(vfo) ? 'true' : undefined}
        >
          {#if receiverInstruments !== undefined && hasDigitReadout(vfo)}
            {@render hostedFrequency()}
          {:else if receiverInstruments === undefined && hasDigitReadout(vfo)}
            <!--
              MOR-1441 REVIEW FIX (severe): `freq` is ALWAYS confirmed radio
              truth (`vfo.frequencyHz`), never `pendingHz` — the pending
              target is display-only, via `pendingDisplayHz`. Passing
              `pendingHz` as `freq` fed the growing pending value back into
              `FrequencyDisplayInteractive`'s own gesture arithmetic
              (`adjustFreqByDigit(freq, ...)`), which itself feeds the
              MOR-1425 tuning accumulator's delta — a positive-feedback
              runaway reproduced by the verifier (10 ticks of +10 Hz intent
              measured out to +1910 Hz actual; 30 ticks to +15.7 MHz).

              MOR-1480: this wrapper `<span>` is ALREADY the
              `[data-vfo-tile]`-wrapped `[data-vfo-freq]` hook
              `isFrequencyDisplayFocused()` reads (with `data-freq-tunable`
              on this SAME element, per the tests above) — `vfoFreqHook={false}`
              stops `FrequencyDisplayInteractive` from nesting a second,
              redundant `[data-vfo-freq]` inside it.
            -->
            <FrequencyDisplayInteractive
              freq={vfo.frequencyHz}
              {displayHz}
              disabled={readoutDisabled(vfo)}
              contextKey={`${frequencyLifetimeKey ?? 'unscoped'}:${viewModel.topologyId}:${vfo.receiver}:${slotKey(vfo.slot)}`}
              pendingDisplayHz={pendingHz}
              pendingAnnouncement={pendingHz !== null ? t('core.vfo.freq.pendingAnnouncement') : undefined}
              selectedDigitHint={t('core.vfo.freq.selectedDigitHint')}
              compact={appearance === 'semantic'}
              active={vfo.isActive}
              receiver={vfo.receiver === 'SUB' ? 'sub' : 'main'}
              {...tuneBounds()}
              onFreqChange={(hz) => tuneFrequency(vfo, hz)}
              vfoFreqHook={false}
            />
          {:else}
            <!--
              MOR-1482 (owner ruling, session 19) — the tile frequency
              self-renders unconditionally, the SAME MOR-1322 option-(b)
              precedent the tunable branch above already follows: the
              design-language grammar opts OUT of this slot's TEXT. A
              language's hero-ranked, grouped-digit grammar (studioline's
              `THIN_SPACE`-separated groups, fieldline's ungrouped run) is
              built for a hero-scale mount; flattened to a plain string at
              tile scale it loses its own ranking/geometry and reads as an
              unformatted digit run — worse than the plain fallback it was
              meant to improve on. `freq.attributes` (the region claim) is
              still spread on this `<span>` above, unconditionally — a
              language keeps its hooks on the tile even though it no longer
              supplies the tile's text. `frequencyDisplay`'s `.text` output
              is therefore unconsumed in production (see the doc note next
              to `RendererDisplay.text` in `design-language-renderers.ts`);
              a future hero-scale mount (not this tile) is the intended
              consumer.
            -->
            {formatFrequency(displayHz)}
          {/if}
        </span>
        <span class="vfo-mode" class:vfo-mode-unlit={displayMode === null}>{displayMode ?? ''}{displayFilter ? ` / ${displayFilter}` : ''}</span>
        {#if memoryTag}
          <!-- MOR-5759: the same tag the Standard panel tray draws, through the
               one show rule. On the SDR and semantic tiles only MAIN's
               selected slot carries it; the shared `MemoryTag` picks the form
               that fits the tile. -->
          <span class="vfo-badge vfo-badge-memory"><MemoryTag tag={memoryTag} /></span>
        {/if}
        {#if vfo.isTxTarget}
          <span class="vfo-badge" data-vfo-tx-badge>{t('core.vfo.txTarget.label')}</span>
        {/if}
        {#if selectable}
          {@const selectReason = selectReasonText(vfo)}
          <button
            type="button"
            class="vfo-select"
            data-vfo-select
            disabled={selectDisabled}
            title={selectReason}
            aria-describedby={reasonId(`select-${i}`, selectReason)}
            aria-label={t('core.vfo.selectAction', { label: vfo.label })}
            onclick={() => selectVfo(vfo)}
          >
            {vfo.label}
          </button>
          {#if selectReason !== undefined}
            <span id={reasonId(`select-${i}`, selectReason)} class="sr-only">{selectReason}</span>
          {/if}
        {:else}
          <!--
            MOR-1482 — `.vfo-role` above already paints this tile's identity
            (byte-identical to `vfo.label` in every real case: 'relative' and
            'slotted' slots both carry the exact same string via the adapter,
            per `radio-view-model-adapter.ts`; only the rare 'unknown'-slot
            case differs). A second painted copy read as a duplicated label
            strip. `sr-only` keeps this span in the DOM (assistive tech and
            the `[data-vfo-label]` hook both still see it) without a second
            visible copy of the same words.
          -->
          <span class="vfo-label sr-only" data-vfo-label>{vfo.label}</span>
        {/if}
      </div>
  {/snippet}
  {#snippet identitySelectors()}
  {#if !suppressIdentitySelectors && relativeReceiver !== null}
    {@const absoluteReason = disabled
      ? t('core.vfo.select.receiverUnavailableReason')
      : relativeSelectionPending
        ? t('core.vfo.select.pendingReason')
        : undefined}
    {@const absoluteReasonId = reasonId('select-absolute', absoluteReason)}
    <div class="vfo-identity-selectors" data-testid="vfo-identity-selectors">
      <button
        type="button" class="vfo-select" class:is-selected-slot={retainedKey === 'A'}
        data-vfo-select-absolute="A" data-retained-selection={retainedKey === 'A'}
        title={absoluteReason ?? linkReason
          ?? (knownPairSelectors ? undefined : relativeSelectionHelp)} aria-label="Select VFO A"
        aria-describedby={absoluteReasonId}
        disabled={disabled || relativeSelectionPending}
        onclick={() => selectAbsoluteSlot('A')}
      >Select VFO A</button>
      <button
        type="button" class="vfo-select" class:is-selected-slot={retainedKey === 'B'}
        data-vfo-select-absolute="B" data-retained-selection={retainedKey === 'B'}
        title={absoluteReason ?? linkReason
          ?? (knownPairSelectors ? undefined : relativeSelectionHelp)} aria-label="Select VFO B"
        aria-describedby={absoluteReasonId}
        disabled={disabled || relativeSelectionPending}
        onclick={() => selectAbsoluteSlot('B')}
      >Select VFO B</button>
      {#if absoluteReason !== undefined}
        <span id={absoluteReasonId} class="sr-only">{absoluteReason}</span>
      {/if}
    </div>
  {/if}
  {/snippet}

  {#snippet radioWideContent()}
  {#if showRadioWideFacts}
    {#if viewModel.radioWideIndicators}
      <VfoIndicatorRow
        radioWide={viewModel.radioWideIndicators}
        {appearance}
        {continuitySession}
      />
    {/if}
    <VfoOperationGroup
      {appearance}
      scheme={viewModel.vfoScheme}
      projection={vfoOperations}
      controls={operationControls}
      digest={hasVfoPair ? {
        rx: formatFrequency(rxFrequencyHz),
        tx: formatFrequency(txFrequencyHz),
        splitState: viewModel.split.status === 'known' ? String(viewModel.split.value) as 'true' | 'false' : 'mixed',
      } : undefined}
      onIntent={handleOperationIntent}
    />
  {/if}
  {/snippet}

  {#snippet standardOperationContent()}
    <VfoOperationGroup
      {appearance}
      scheme={viewModel.vfoScheme}
      projection={vfoOperations}
      controls={operationControls}
      onIntent={handleOperationIntent}
    />
  {/snippet}

  {#snippet standardPairSelectors(pair: { receiver: ReceiverId; left: VfoViewModel; right: VfoViewModel; absolute: boolean })}
    {#if pair.absolute}
    <!--
      MOR-2509 bridge: the A/B selector keys render through HardwareButton;
      the edge-left indicator says which slot is active
      (`data-standard-select-vfo` keeps the pinned e2e hook).
    -->
    <div class="standard-vfo-selectors" aria-label="Select VFO">
      {#each [pair.left, pair.right] as vfo (slotKey(vfo.slot))}
        {@const slot = vfo.slot.kind === 'slotted' ? vfo.slot.id : '—'}
        <HardwareButton
          indicator="edge-left"
          color="cyan"
          active={vfo.isActiveSlot}
          ariaLabel={`SELECT ${slot}`}
          disabled={disabled || (!relativeVfoReadback && vfo.isActiveSlot)}
          data={{ 'standard-select-vfo': slot }}
          onclick={() => selectVfo(vfo)}
        >{slot}</HardwareButton>
      {/each}
    </div>
    {:else if !suppressIdentitySelectors && relativeReceiver !== null}
      {@const absoluteReason = disabled ? t('core.vfo.select.receiverUnavailableReason') : relativeSelectionPending ? t('core.vfo.select.pendingReason') : undefined}
      {@const absoluteReasonId = reasonId('select-absolute', absoluteReason)}
      <div class="standard-vfo-selectors" aria-label="Select VFO">
        {#each ABSOLUTE_SELECT_IDS as id (id)}
          <HardwareButton indicator="edge-left" color="cyan" ariaLabel={`SELECT ${id}`}
            active={retainedKey === id}
            title={absoluteReason ?? linkReason
              ?? (knownPairSelectors ? undefined : relativeSelectionHelp)}
            describedBy={absoluteReasonId} disabled={disabled || relativeSelectionPending}
            data={{ 'standard-select-vfo': id, 'vfo-select-absolute': id,
              'retained-selection': retainedKey === id }}
            onclick={() => selectAbsoluteSlot(id)}
          >{id}</HardwareButton>
        {/each}
      </div>
      {#if absoluteReason !== undefined}<span id={absoluteReasonId} class="sr-only">{absoluteReason}</span>{/if}
    {/if}
  {/snippet}

  {#snippet receiverInstrument(receiver: ReceiverId)}
    {@const meterHandle = receiver === 'MAIN'
      ? receiverInstruments?.mainSMeter : receiverInstruments?.subSMeter}
    {#snippet hostedMeterFrame(frame: SignalMeterFrame)}
      <LinearSMeter {frame} compact
        lowerScale={receiverInstruments?.powerLowerScaleFor?.(receiver)}
        variant={appearance === 'sdr' ? 'sdr-screen' : 'vfo-wide'} />
    {/snippet}
    {#snippet hostedMeter()}
      {#if meterHandle}{@render meterHandle(hostedMeterFrame)}{/if}
    {/snippet}
    <section class="receiver-instrument" data-receiver-instrument={receiver}
      class:instrument-active={viewModel.vfos.some((vfo) => vfo.receiver === receiver && vfo.isActive)}
      aria-label={`${receiver} instrument`}>
      <VfoIndicatorRow indicator={receiverIndicators.find((item) => item.receiver === receiver)} {appearance}
        slotLabel={instrumentSlot(receiver)} {continuitySession}
        sMeter={receiverInstruments === undefined ? undefined : hostedMeter}>
        <div class="freq-stack">
          {#each viewModel.vfos as vfo, i (vfo.receiver + ':' + i)}
            {#if vfo.receiver === receiver}{@render vfoTile(vfo, i)}{/if}
          {/each}
        </div>
      </VfoIndicatorRow>
    </section>
  {/snippet}

  {#snippet standardInstrument(receiver: ReceiverId, fixed: VfoViewModel | undefined)}
    {@const records = viewModel.vfos.filter((item) => item.receiver === receiver)}
    {@const activeSlot = records.find((item) => item.isActiveSlot)}
    {@const dominant = fixed ?? activeSlot ?? (records.length === 1 ? records[0] : undefined)}
    {@const indicator = receiverIndicators.find((item) => item.receiver === receiver)}
    {@const frequencyHandle = receiver === 'MAIN'
      ? receiverInstruments?.mainFrequency : receiverInstruments?.subFrequency}
    {@const meterHandle = receiver === 'MAIN'
      ? receiverInstruments?.mainSMeter : receiverInstruments?.subSMeter}
    {#snippet hostedFrequency()}
      {@render frequencyHandle!({ compact: false, vfoFreqHook: false })}
    {/snippet}
    {#snippet hostedMeterFrame(frame: SignalMeterFrame)}
      <LinearSMeter {frame} compact
        label={dominant ? (dominant.slot.kind === 'slotted' ? dominant.slot.id : roleLabel(dominant)) : '—'}
        lowerScale={receiverInstruments?.powerLowerScaleFor?.(receiver)}
        variant="vfo" />
    {/snippet}
    {#snippet hostedMeter()}
      {#if meterHandle}{@render meterHandle(hostedMeterFrame)}{/if}
    {/snippet}
    {@const choices = fixed ? [] : viewModel.vfos.flatMap((choice, index) =>
        choice.receiver === receiver && choice !== dominant
          ? [{
              key: String(index), receiver: choice.receiver === 'SUB' ? 'sub' as const : 'main' as const,
              slot: slotKey(choice.slot), label: roleLabel(choice),
              frequencyText: formatFrequency(observationValue(choice.display?.frequencyHz, choice.frequencyHz)),
              active: choice.isActive, activeSlot: choice.isActiveSlot, txTarget: choice.isTxTarget,
              selectedSlot: choice.isSelectedSlot === true,
              disabled: disabled || choice.slot.kind === 'unknown' || choice.slot.kind === 'relative',
              reason: choice.slot.kind === 'relative' ? identityOnlyReasonText() : selectReasonText(choice),
            }]
          : [])}
    <section class="receiver-instrument standard-receiver" data-receiver-instrument={receiver}
      data-standard-vfo-slot={fixed?.slot.kind === 'slotted' ? fixed.slot.id : undefined}
      data-testid="vfo-indicator-row" data-indicator-receiver={receiver}
      data-indicator-operational={indicator?.availability.operational}
      aria-label={`${receiver} receiver indicators`}>
      <div class="vfo-tile" class:is-active={dominant?.isActive}
        data-indicator-receiver={receiver} data-vfo-dominant={dominant ? 'known' : 'unknown'}
        data-vfo-tile={dominant ? '' : undefined} data-vfo-receiver={dominant ? receiver : undefined}
        data-vfo-slot={dominant ? slotKey(dominant.slot) : undefined}
        data-vfo-active={dominant?.isActive} data-vfo-active-slot={dominant?.isActiveSlot}
        data-vfo-tx-target={dominant?.isTxTarget}>
        <VfoPanel
          receiver={receiver === 'SUB' ? 'sub' : 'main'} receiverLabel={fixed ? roleLabel(fixed) : receiver}
          frequency={receiverInstruments !== undefined && dominant && frequencyHandle
            && (fixed === undefined || fixed.isActiveSlot)
            ? hostedFrequency : undefined}
          freq={dominant?.frequencyHz ?? null}
          displayHz={(receiverInstruments === undefined || (fixed !== undefined && !fixed.isActiveSlot)) && dominant
            ? observationValue(dominant.display?.frequencyHz, dominant.frequencyHz) : undefined}
          pendingDisplayHz={receiverInstruments === undefined && dominant
            ? pendingFrequencyHz?.[receiver] ?? null : undefined}
          frequencyState={dominant?.display?.frequencyHz.state ?? (dominant?.frequencyHz == null ? 'unknown' : 'current')}
          contextKey={receiverInstruments === undefined
            ? `${frequencyLifetimeKey ?? 'unscoped'}:${viewModel.topologyId}:${receiver}:${dominant ? slotKey(dominant.slot) : 'unknown'}`
            : undefined}
          frequencyDisabled={!dominant || (fixed !== undefined && !fixed.isActiveSlot) || readoutDisabled(dominant)}
          tuneMinHz={viewModel.band?.tuneMinHz ?? null}
          tuneMaxHz={viewModel.band?.tuneMaxHz ?? null}
          controlsDisabled={fixed !== undefined && !fixed.isActiveSlot}
          mode={displayModeOrFilter(dominant, dominant?.display?.mode, dominant?.mode ?? null,
            undefined)}
          filter={displayModeOrFilter(dominant, dominant?.display?.filter, dominant?.filter ?? null,
            viewModel.modeFilter?.currentFilter)}
          sValue={indicator?.sMeter.availability.operational && indicator.sMeter.reading.status === 'known'
            && Number.isFinite(indicator.sMeter.reading.value) ? indicator.sMeter.reading.value : null}
          sMeter={receiverInstruments === undefined || (fixed && !fixed.isActiveSlot) ? undefined : hostedMeter}
          meterPresent={(fixed === undefined || fixed.isActiveSlot) && (indicator?.sMeter.availability.structural ?? false)}
          meterOperational={indicator?.sMeter.availability.operational ?? false}
          meterSource={indicator?.sMeter.source}
          {continuitySession}
          isActive={dominant?.isActive ?? false}
          sections={standardPanelSections(indicator, dominant, receiver)}
          slotChoices={choices}
          reserveMeterSpace={fixed !== undefined && !fixed.isActiveSlot}
          onFreqChange={receiverInstruments === undefined && dominant
            ? (hz) => tuneFrequency(dominant, hz) : undefined}
          onFrequencyClick={dominant && onOpenFrequencyEntry
            ? (trigger) => onOpenFrequencyEntry({ receiver: dominant.receiver, slot: dominant.slot }, trigger)
            : undefined}
          onSelectSlot={(key) => {
            const choice = viewModel.vfos[Number(key)];
            if (choice) selectVfo(choice);
          }}
          onSelectHeader={fixed?.slot.kind === 'slotted' && isSelectable(fixed) && !disabled
            ? () => selectVfo(fixed) : undefined}
          headerReason={panelHeaderReason(fixed)}
          linkReason={linkReason}
        />
      </div>
    </section>
  {/snippet}

  {#snippet standardCompactSecond(receiver: ReceiverId, record: VfoViewModel)}
  <!--
    MOR-6727 — the unknown-identity pair's second record, COMPACT. The pair
    whose slots are not both observed (a link that cannot name them, or a
    selection the radio never reported) renders ONE clear active readout —
    the full card above — and the other VFO as one quiet row: its name, its
    frequency in the same dot convention as every tile, its mode. No panel
    header, no select control (identity is chosen on the bridge keys), no
    second meter. The name and the readout keep the same tooltips the two
    full cards carried, so nothing about the link claim changes — only the
    geometry does. Shared: every non-absolute pair WITH something to show
    renders through here; an empty record renders nothing at all (see the
    pair branch below and `compactSecondHasContent`).
  -->
    {@const nameReason = panelHeaderReason(record) ?? linkReason}
    {@const mode = displayModeOrFilter(record, record.display?.mode, record.mode ?? null,
      undefined)}
    {@const filter = displayModeOrFilter(record, record.display?.filter, record.filter ?? null,
      viewModel.modeFilter?.currentFilter)}
    <section class="receiver-instrument standard-receiver standard-compact-secondary"
      data-receiver-instrument={receiver} data-compact-secondary
      aria-label={`${receiver} second VFO`}>
      <!--
        MOR-6727 — the compact row IS the second VFO tile: it keeps the full
        `data-vfo-*` hook set the tile consumers read (focus target, keyboard
        map, tile counts), with the compact look from the classes alone.
      -->
      <div class="vfo-compact-row"
        data-vfo-tile
        data-vfo-receiver={record.receiver}
        data-vfo-slot={slotKey(record.slot)}
        data-vfo-active={record.isActive}
        data-vfo-active-slot={record.isActiveSlot}
        data-vfo-selected-slot={record.isSelectedSlot === true}
        data-vfo-tx-target={record.isTxTarget}
      >
        <span class="vfo-role" title={nameReason}>{roleLabel(record)}</span>
        <span class="vfo-mode" class:vfo-mode-unlit={mode === null}>{mode ?? ''}{filter ? ` / ${filter}` : ''}</span>
        <span class="vfo-freq" data-vfo-freq data-freq-tunable="false"
          data-display-state={record.display?.frequencyHz.state
            ?? (record.frequencyHz == null ? 'unknown' : 'current')}
          title={linkReason}
          >{formatFrequency(observationValue(record.display?.frequencyHz, record.frequencyHz))}</span>
      </div>
    </section>
  {/snippet}

  {#if appearance !== 'semantic' && showVfoList}
    <div class="instrument-panel" data-testid="vfo-instrument-panel">
      {#if standardPair}
        <!--
          MOR-6727 — one clear active readout: the pair whose slots are not
          both observed renders the active record full and the other one
          compact (see `standardCompactSecond`) — or nothing at all when
          that record has nothing to show (see `compactSecondHasContent`):
          no empty block, and the card plus the bridge use the header width.
          The absolute (A/B known) pair below is untouched.
        -->
        {@const fullRecord = standardPair.left.isActive || !standardPair.right.isActive
          ? standardPair.left : standardPair.right}
        {@const compactRecord = fullRecord === standardPair.left
          ? standardPair.right : standardPair.left}
        {#if standardPair.absolute}
          {@render standardInstrument(standardPair.receiver, standardPair.left)}
        {:else}
          {@render standardInstrument(standardPair.receiver, fullRecord)}
        {/if}
        <div class="bridge standard-pair-bridge" data-instrument-bridge>
          {@render standardPairSelectors(standardPair)}
          {@render standardOperationContent()}
        </div>
        {#if standardPair.absolute}
          {@render standardInstrument(standardPair.receiver, standardPair.right)}
        {:else if compactSecondHasContent(compactRecord)}
          {@render standardCompactSecond(standardPair.receiver, compactRecord)}
        {/if}
      {:else}
      {#if instrumentReceivers[0]}
        {#if appearance === 'standard'}{@render standardInstrument(instrumentReceivers[0], undefined)}
        {:else}{@render receiverInstrument(instrumentReceivers[0])}{/if}
      {/if}
      {#if showRadioWideFacts}
        <div class="bridge" data-instrument-bridge>
          {#if appearance !== 'standard'}{@render activeReceiverStatus()}{/if}
          {@render identitySelectors()}
          {#if appearance === 'standard'}{@render standardOperationContent()}
          {:else}{@render radioWideContent()}{/if}
        </div>
      {/if}
      {#each instrumentReceivers.slice(1) as receiver (receiver)}
        {#if appearance === 'standard'}{@render standardInstrument(receiver, undefined)}
        {:else}{@render receiverInstrument(receiver)}{/if}
      {/each}
      {/if}
    </div>
  {:else}
    {#if appearance !== 'semantic' && !showVfoList}{@render activeReceiverStatus()}{/if}
    {#if showVfoList}
      <div class="vfo-list" data-testid="vfo-list">
        {#each listVfos as vfo, i (vfo.receiver + ':' + i)}{@render vfoTile(vfo, i)}{/each}
      </div>
      {@render identitySelectors()}
      {#if receiverIndicators.length > 0}
        <div class="receiver-indicators" data-testid="vfo-receiver-indicators">
          {#each receiverIndicators as indicator (indicator.receiver)}
            {@const meterHandle = indicator.receiver === 'MAIN'
              ? receiverInstruments?.mainSMeter : receiverInstruments?.subSMeter}
            {#snippet hostedMeterFrame(frame: SignalMeterFrame)}
              <LinearSMeter {frame} compact variant="vfo-wide"
                lowerScale={receiverInstruments?.powerLowerScaleFor?.(indicator.receiver)} />
            {/snippet}
            {#snippet hostedMeter()}
              {#if meterHandle}{@render meterHandle(hostedMeterFrame)}{/if}
            {/snippet}
            <VfoIndicatorRow {indicator} {continuitySession}
              sMeter={receiverInstruments === undefined ? undefined : hostedMeter} />
          {/each}
        </div>
      {/if}
    {/if}
    {@render radioWideContent()}
  {/if}
</div>

<style>
  /* Semantic-neutral layout only — existing --v2-* theme tokens, sensible fallbacks. */
  .vfo-surface { display: flex; flex-direction: column; gap: 8px; font-family: 'Roboto Mono', monospace; color: var(--v2-text-primary, #e8e8e8); }
  .active-receiver { margin: 0; font-size: 11px; color: var(--v2-text-subdued, rgba(255, 255, 255, 0.55)); }
  .active-receiver-value { display: inline-block; min-width: 5ch; font-variant-numeric: tabular-nums; }
  .active-receiver-unlit { color: var(--dl-vfo-unlit-text, var(--v2-text-muted, #5a6875)); }
  .vfo-list { display: flex; flex-wrap: wrap; gap: 6px; }
  .receiver-indicators { display: grid; gap: 6px; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); }
  .vfo-tile { display: flex; align-items: center; gap: 6px; padding: 4px 8px; border: 1px solid var(--v2-border-panel, rgba(255, 255, 255, 0.12)); border-radius: 4px; background: var(--v2-bg-panel, rgba(255, 255, 255, 0.03)); }
  /* MOR-1260: style, not colour — forced-colors keeps the shape. The mark is
     an outline drawn INSIDE the tile, so the border keeps its 1px geometry and
     a MAIN↔SUB switch never moves the layout. */
  .vfo-tile.is-selected-slot { border-color: var(--v2-accent-cyan, #00d4ff); }
  .vfo-tile.is-selected-slot .vfo-role { color: var(--v2-accent-cyan, #00d4ff); }
  .vfo-tile.is-active { border-color: var(--v2-accent-cyan, #00d4ff); outline-width: 3px; outline-style: double; outline-color: var(--v2-accent-cyan, #00d4ff); outline-offset: -3px; }
  .vfo-role, .vfo-role-measure { font-weight: 700; font-variant-numeric: tabular-nums; }
  .vfo-role { color: var(--v2-text-secondary, rgba(255, 255, 255, 0.8)); min-width: var(--vfo-role-width); white-space: nowrap; }
  .vfo-role-measure { position: absolute; visibility: hidden; pointer-events: none; white-space: nowrap; }
  .vfo-role-unlit { color: var(--dl-vfo-unlit-text, var(--v2-text-muted, #5a6875)); }
  /* MOR-2655 — an unread frequency/mode draws nothing in a reserved box. The
     reservation is in `ch` (the tile font is monospace), sized from the
     widest text the slot can render across the shipped rigs: the frequency
     fallback tops out at IC-9700's 1_300_000_000 → '1300.000.000' (12ch);
     the mode spans at FTX-1's longest [modes].list label 'DATA-FM-N' plus
     the longest FILn filter (9 + ' / ' + 4 = 16ch). */
  .vfo-freq-unlit, .vfo-mode-unlit { display: inline-block; }
  .vfo-freq-unlit { min-width: 12ch; }
  .vfo-mode-unlit { min-width: 16ch; }
  [data-vfo-appearance='semantic'] .vfo-tile { position: relative; }
  .vfo-badge { padding: 1px 4px; border-radius: 3px; font-size: 10px; color: var(--v2-accent-red, #ff2020); border: 1px solid var(--v2-accent-red, #ff2020); }

  /* MOR-5759: the memory tag is a quiet label, not the red TX mark. MOR-5853:
     it is the item of the tile that gives way — the digits and the mode never
     are — and the shared `MemoryTag` inside draws the form that fits. */
  .vfo-badge-memory { color: var(--v2-text-secondary, rgba(255, 255, 255, 0.8)); border-color: var(--v2-border-panel, rgba(255, 255, 255, 0.12)); min-width: 0; }
  /* MOR-5853: for that to hold the tile itself must be allowed to be narrower
     than its content — a tile of the wrapping `.vfo-list` otherwise keeps at
     least the tag's full width and overflows the list — and every other item
     of the tile must keep its width. */
  .vfo-tile { min-width: 0; }
  .vfo-tile:has(.vfo-badge-memory) > :not(.vfo-badge-memory) { flex-shrink: 0; }
  .vfo-select { border: 1px solid var(--v2-border-panel, rgba(255, 255, 255, 0.12)); border-radius: 4px; background: transparent; color: inherit; cursor: pointer; padding: 3px 6px; }
  .vfo-select:disabled { color: var(--v2-text-disabled, rgba(255, 255, 255, 0.3)); cursor: not-allowed; }
  .vfo-identity-selectors { display: flex; gap: 6px; flex-wrap: wrap; }
  /* MOR-1481: the `aria-describedby` target for a disabled control's reason
     — present for screen readers, never painted (the `title` attribute
     already carries the sighted-hover channel). Mirrors `TxAuxSurface`. */
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }

  /* Receiver/bridge composition ported from v2.11.1 SdrVfoScreen and VfoHeader. */
  /* MOR-2509: one source for the block inset both sides of a row read — the
     panel wrappers as padding, the bridge as margin-block — so the bridge's
     visible box always lines up with the panels'. Pinned by
     `VfoSurface.panel-rows.test.ts`. */
  .instrument-panel {
    display: flex; align-items: stretch; width: 100%; min-width: 0;
    --vfo-instrument-inset-block: 6px;
    /* MOR-2509: the deck's bridge-width token. */
    --vfo-bridge-width: 180px;
    background: linear-gradient(180deg, var(--v2-bg-gradient-start, #0a0e14) 0%, var(--v2-bg-panel, #05080c) 100%);
    border: 1px solid var(--v2-border-panel, #18222d); border-radius: 4px;
  }
  /* MOR-2509: the row stretches every wrapper to the tallest item (bridge
     included); the wrapper is a column so its tile grows to the same edge.
     Pinned by `VfoSurface.panel-rows.test.ts`. */
  .receiver-instrument {
    flex: 1 1 490px; min-width: 0;
    display: flex; flex-direction: column;
    padding: var(--vfo-instrument-inset-block) 12px;
  }
  .receiver-instrument > :global(.indicator-row) { flex: 1 1 auto; min-height: 0; }
  .receiver-instrument + .receiver-instrument { border-left: 1px solid var(--v2-border-panel, #18222d); }
  .bridge {
    flex: 0 0 var(--vfo-bridge-width); min-width: 0; display: flex; flex-direction: column;
    justify-content: center; gap: 10px; padding: 10px;
    margin-block: var(--vfo-instrument-inset-block);
    border-inline: 1px solid var(--v2-border-panel, #18222d);
  }
  .freq-stack { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
  .receiver-instrument :where(.vfo-tile) {
    display: grid; grid-template-columns: 1fr auto; gap: 6px;
    padding: 0; border: 0; background: transparent;
  }
  .receiver-instrument .vfo-role { grid-column: 1; grid-row: 1; font-size: 12px; letter-spacing: .1em; }
  .receiver-instrument .vfo-mode { font-size: 12px; grid-column: 1; }
  .receiver-instrument .vfo-freq {
    grid-column: 1 / -1; grid-row: 3; white-space: nowrap;
    font-size: clamp(26px, 3.6vw, 52px); line-height: 1.2; letter-spacing: .01em;
    color: var(--v2-text-dim, #6f8196); text-align: right; margin: 20px 0 6px;
  }
  /* The face owns geometry; the selected design language owns numeral weight
     and font family. The interactive primitive must inherit that typography. */
  .receiver-instrument :where(.vfo-freq) { font-weight: 700; }
  .receiver-instrument .vfo-freq :global(.freq) {
    font-size: inherit; line-height: inherit; font-weight: inherit; font-family: inherit;
  }
  /* A retained null primitive keeps the established instrument placeholder paint. */
  .receiver-instrument .vfo-freq.display-unknown :global(.freq) {
    font: inherit; letter-spacing: inherit; color: inherit; text-shadow: inherit;
  }
  .receiver-instrument .is-active .vfo-freq {
    color: var(--v2-vfo-main-freq-active, #7cfce5);
    text-shadow: var(--v2-vfo-main-freq-glow);
  }
  .receiver-instrument .secondary-slot .vfo-freq { font-size: 18px; margin: 2px 0; }
  .receiver-instrument .vfo-select { justify-self: end; grid-column: 2; grid-row: 1 / 3; }
  .bridge .vfo-identity-selectors { flex-direction: column; }
  [data-vfo-appearance='standard'] .instrument-panel:not(:has(> .standard-pair-bridge)) {
    --vfo-instrument-inset-block: 8px;
  }
  [data-vfo-appearance='standard'] .receiver-instrument { padding: var(--vfo-instrument-inset-block); }
  [data-vfo-appearance='standard'] .instrument-active {
    border: 1px solid var(--v2-accent-cyan, #00d4ff); border-radius: 4px;
    box-shadow: 0 0 6px rgba(0,212,255,.3), inset 0 0 16px rgba(0,212,255,.06);
  }
  [data-vfo-appearance='standard'] .bridge {
    --vfo-bridge-width: 212px;
    justify-content: stretch;
    padding: 12px 10px;
    background: var(--dl-vfo-bridge-background, linear-gradient(180deg, #161c23, #0f141a));
    box-shadow: var(--dl-vfo-bridge-shadow, inset 0 1px 0 rgba(255, 255, 255, 0.05), 0 6px 18px rgba(0, 0, 0, 0.5));
  }
  [data-vfo-appearance='standard'] .bridge .vfo-select { min-height: 28px; }
  [data-vfo-appearance='standard'] .standard-receiver[data-standard-vfo-slot] {
    flex: 1 1 0;
    --btn-compact-min-height: 18px;
    --btn-compact-padding-block: 1px;
    --btn-compact-padding-inline: 4px;
    --btn-compact-font-size: 9px;
  }
  @media (min-width: 951px) and (max-width: 1280px) {
    [data-vfo-appearance='standard'] .standard-receiver[data-standard-vfo-slot] {
      --btn-compact-min-height: 14px;
      --btn-compact-padding-block: 0;
      --btn-compact-padding-inline: 3px;
    }
  }
  [data-vfo-appearance='standard'] .standard-pair-bridge {
    flex: 0 0 var(--vfo-bridge-width);
    justify-content: stretch;
    padding: 12px 10px;
    gap: 0;
    --btn-font-size: 12px;
  }
  [data-vfo-appearance='standard'] .standard-pair-bridge :global(.vfo-ops[data-vfo-operation-appearance='standard']) {
    display: contents;
  }
  [data-vfo-appearance='standard'] .bridge:not(.standard-pair-bridge) {
    --btn-font-size: 12px;
  }
  [data-vfo-appearance='standard'] .standard-pair-bridge :global(.shared-indicators .facts) {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 3px;
  }
  [data-vfo-appearance='standard'] .standard-pair-bridge :global(.shared-indicators .fact) {
    min-width: 0;
    text-align: center;
  }
  [data-vfo-appearance='standard'] .standard-pair-bridge :global(.shared-indicators .rf-lamp:empty) {
    display: none;
  }
  [data-vfo-appearance='standard'] .standard-pair-bridge :global(.split-digest) {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 3px;
  }
  [data-vfo-appearance='standard'] .standard-pair-bridge :global(.split-digest > span) {
    min-width: 0;
    text-align: center;
  }
  .standard-vfo-selectors {
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px;
    flex: 1 1 0; min-height: 28px; margin-block-end: 6px;
  }
  .standard-vfo-selectors > :global(button) { min-width: 0; width: 100%; height: 100%; }
  .standard-tx-target {
    display: block; padding: 3px 5px; border: 1px solid var(--v2-accent-red, #ff2020);
    border-radius: 3px; color: var(--v2-accent-red, #ff2020); font-size: 9px;
    font-weight: 700; text-align: center;
  }
  [data-vfo-appearance='standard'] .receiver-instrument :where(.vfo-tile) {
    grid-template-columns: auto minmax(0, 1fr) auto;
    grid-template-rows: auto auto;
  }
  [data-vfo-appearance='standard'] .receiver-instrument > :where(.vfo-tile) {
    display: block;
    inline-size: 100%;
    flex: 1 1 auto;
    min-height: 0;
  }
  [data-vfo-appearance='standard'] .vfo-role { grid-column: 1; grid-row: 1; }
  [data-vfo-appearance='standard'] .vfo-mode {
    grid-column: 2; grid-row: 1; justify-self: start;
  }
  [data-vfo-appearance='standard'] .vfo-freq {
    grid-column: 1 / -1; grid-row: 2;
  }
  [data-vfo-appearance='standard'] .receiver-instrument .vfo-select {
    grid-column: 3; grid-row: 1 / 3;
  }
  [data-vfo-appearance='standard'] .receiver-instrument .secondary-slot {
    grid-template-columns: auto auto minmax(0, 1fr) auto;
    grid-template-rows: auto;
  }
  [data-vfo-appearance='standard'] .secondary-slot .vfo-role {
    grid-column: 1; grid-row: 1;
  }
  [data-vfo-appearance='standard'] .secondary-slot .vfo-freq {
    grid-column: 2; grid-row: 1; margin: 0;
  }
  [data-vfo-appearance='standard'] .secondary-slot .vfo-mode {
    grid-column: 3; grid-row: 1;
  }
  [data-vfo-appearance='standard'] .receiver-instrument .secondary-slot .vfo-select {
    grid-column: 4; grid-row: 1;
  }
  /* The e2e test "standard 1200px VFO panel does not use narrow mode" pins
     the qualified Standard bridge at 150 px below 1280 px. The unit test "the
     bridge width is one custom property and the standard deck uses the mock-up
     column" pins both that qualified rule and the shared 150 px rule used by
     the SDR appearance at or below 1050 px. The unit test "keeps the longest
     function label inside the 150px column below 1280px" pins the inline-padding
     upper bound that still fits its measured TUNER label. */
  @media (max-width: 1279px) {
    [data-vfo-appearance='standard'] .bridge { --vfo-bridge-width: 150px; padding: 12px 6px; }
  }
  @media (max-width: 1050px) {
    .instrument-panel { flex-wrap: wrap; }
    .receiver-instrument { flex-basis: calc(50% - 90px); }
    .bridge { --vfo-bridge-width: 150px; }
    [data-vfo-appearance='standard'] .standard-receiver[data-standard-vfo-slot] {
      flex-basis: calc(100% - 192px);
    }
    .receiver-instrument .vfo-freq { font-size: 26px; }
  }
  @media (max-width: 760px) {
    .instrument-panel { flex-direction: column; }
    .receiver-instrument, .bridge { flex-basis: auto; }
    .bridge { border-inline: 0; border-block: 1px solid var(--v2-border-panel, #18222d); }
  }

  /* MOR-6727 — the kept selection lights the remembered A/B key through
     the same selected-slot treatment the tiles use. */
  .vfo-select.is-selected-slot {
    border-color: var(--v2-accent-cyan, #00d4ff); color: var(--v2-accent-cyan, #00d4ff);
  }
  /* MOR-6727 — the unknown-identity pair's second record. One quiet row:
     the name, the mode, the compact readout right-aligned. The readout is
     always whole: the column is 300 px and grows with its row instead of
     clipping it (never the half header the shared `.receiver-instrument`
     flex basis would give it); with no second record the card and the
     bridge simply use that width. Where the deck wraps (1050 px and below)
     the row takes its own line under the active card, like the second card
     of the absolute (A/B known) pair, with its readout beside the mode. */
  .standard-compact-secondary { justify-content: center; }
  [data-vfo-appearance='standard'] .standard-compact-secondary {
    flex: 0 0 auto; min-width: 300px;
  }
  .vfo-compact-row {
    display: flex; align-items: baseline; gap: 8px;
  }
  .standard-compact-secondary .vfo-role { flex: none; }
  .standard-compact-secondary .vfo-mode { flex: none; font-size: 12px; }
  /* The attribute selector outranks the design languages' `.vfo-freq` size
     (34 px), which would make this readout as large as the active one. */
  [data-vfo-appearance='standard'] .standard-compact-secondary .vfo-freq {
    flex: none; margin: 0 0 0 auto;
    font-size: 18px; line-height: 1.2; text-align: right; white-space: nowrap;
  }
  @media (max-width: 1050px) {
    [data-vfo-appearance='standard'] .standard-compact-secondary { flex-basis: 100%; }
    [data-vfo-appearance='standard'] .standard-compact-secondary .vfo-freq { margin-left: 0; }
  }
</style>

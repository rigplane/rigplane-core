<script lang="ts">
  import { onDestroy, type Component, type Snippet } from 'svelte';
  import { HardwareButton } from '$lib/Button';
  import { t } from '$lib/i18n';
  import { bindAbsoluteChoiceInstrument } from '../primitives/control-instruments/control-instrument-behavior';
  import ControlInstrumentRendererHost from '../primitives/control-instruments/ControlInstrumentRendererHost.svelte';
  import {
    createAbsoluteChoiceRendererSeat, createFiniteRendererContext,
    type FiniteControlAppearance,
    type FiniteRendererContext,
  } from '../primitives/control-instruments/control-instrument-renderer.svelte';
  import {
    createFrequencyEntryRendererSeat,
    type FrequencyEntryRendererProps,
  } from '../primitives/frequency/frequency-entry-renderer.svelte';
  import BandFrequencyEntry from './BandFrequencyEntry.svelte';
  import {
    defaultPermitLabel, defaultPermitPrefix, defaultPermitStatus,
    formatTuneRanges, interpretFrequencyEntry, mhz, PERMIT_STATUS_TEXTS,
    type BandInstrumentHandles,
  } from './band-instruments';
  import type { RadioViewModel } from './radio-view-model';

  interface ExistingProps {
    view: RadioViewModel | null;
    onSelectBand?: (name: string) => void;
    onEnterFrequency?: (frequencyHz: number) => void;
    entryRendererContext?: FiniteRendererContext | null;
    entryRenderer?: Component<FrequencyEntryRendererProps>;
    frequencyEntryEnabled?: boolean;
    frequencyEntryUnavailableReason?: string;
    /** Whether the fallback key PRINTS its permit sentence. Its accessible name
     *  carries that sentence, and `data-default-permit` the status, either way. */
    showPermitCaption?: boolean;
    children: Snippet<[BandInstrumentHandles]>;
  }
  type RendererSelection = { finiteAppearance?: undefined; rendererContext?: undefined } | {
    finiteAppearance: FiniteControlAppearance<string>;
    rendererContext: FiniteRendererContext | null;
  };
  type Props = ExistingProps & RendererSelection;

  let {
    view, onSelectBand, onEnterFrequency, finiteAppearance, rendererContext,
    entryRendererContext, entryRenderer, frequencyEntryEnabled = true,
    frequencyEntryUnavailableReason, showPermitCaption = true, children,
  }: Props = $props();

  const uid = $props.id();
  let compactCopies = 0;
  /** A layout may place the compact choice more than once: every rendered
   *  copy takes its own id prefix. */
  const nextCompactCopyId = (): string => `${uid}-band-${++compactCopies}`;
  let band = $derived(view?.band);
  let receiverKnown = $derived(view?.activeReceiver.status === 'known');
  let boundsKnown = $derived(
    band !== undefined && band.tuneMinHz !== null && band.tuneMaxHz !== null,
  );
  let entryAuthorityAvailable = $derived(entryRendererContext !== null);
  let entryText = $state('');
  let bandWasPresent = $state<boolean | undefined>(undefined);
  // MOR-6382: the draft is validated against the declared range PAIRS, not
  // just the outer envelope — a value in a gap between ranges parses to
  // nothing, so the entry shows it as rejected (kept, with the range text)
  // instead of clearing it on a commit that would send nothing.
  let interpretedHz = $derived(
    boundsKnown && band?.tuneMinHz != null && band?.tuneMaxHz != null
      ? interpretFrequencyEntry(entryText, band.tuneMinHz, band.tuneMaxHz, band.tuneRanges) : null,
  );
  let entryReady = $derived(
    entryAuthorityAvailable && frequencyEntryEnabled && receiverKnown && boundsKnown && interpretedHz !== null,
  );
  let entryValidation = $derived(
    !entryAuthorityAvailable || !frequencyEntryEnabled || !receiverKnown || !boundsKnown ? 'unavailable' as const
      : entryText.trim() === '' ? 'empty' as const
        : interpretedHz === null ? 'rejected' as const : 'accepted' as const,
  );
  let entryHint = $derived(entryReady && interpretedHz !== null ? `→ ${mhz(interpretedHz)}` : '');
  // MOR-6382: the text names each declared pair, so a gap between ranges is
  // never presented as tunable. One pair renders exactly like the old
  // envelope text.
  let entryRangeText = $derived(boundsKnown && band?.tuneMinHz != null && band?.tuneMaxHz != null
    ? formatTuneRanges(band.tuneRanges) : '');
  let entryUnavailableReason = $derived(frequencyEntryUnavailableReason ?? (!boundsKnown
    ? t('core.band.entry.reason.boundsUnknown')
    : !receiverKnown ? t('core.band.entry.reason.receiverUnconfirmed') : undefined));
  // MOR-6382: a rejected draft stays in the field (only a commit or Cancel
  // clears it), so the reason it parses to nothing renders next to it —
  // a grey Set never stands unexplained. 'rejected' implies known bounds,
  // so the range text it names is never empty here.
  let entryRejectedReason = $derived(entryValidation === 'rejected'
    ? t('core.band.entry.reason.rejected', { range: entryRangeText }) : undefined);

  $effect(() => {
    const present = band !== undefined;
    if (bandWasPresent === true && !present) entryText = '';
    bandWasPresent = present;
  });

  const selectBand = (name: string): void => {
    const choice = band?.bandChoices.find(candidate => candidate.name === name);
    if (receiverKnown && choice) onSelectBand?.(choice.name);
  };
  const bandChoiceBehavior = bindAbsoluteChoiceInstrument<string>(() => ({
    choices: band?.bandChoices.map(choice => choice.name) ?? [],
    selected: band?.currentBand.reading.status === 'known' ? band.currentBand.reading.value : undefined,
    available: receiverKnown && band !== undefined,
    invoke: selectBand,
  }));
  const bandChoiceSeat = createAbsoluteChoiceRendererSeat<string>(() => ({
    context: band === undefined ? null : rendererContext ?? null,
    label: 'Band',
    reading: band?.currentBand.reading ?? { status: 'unknown' },
    available: receiverKnown && band !== undefined,
    options: (band?.bandChoices ?? []).map(choice => ({
      value: choice.name,
      label: choice.name,
      caption: defaultPermitLabel(choice),
    })),
    invoke: selectBand,
  }));
  const fallbackEntryContext = createFiniteRendererContext();

  /** MOR-2684: ONE width for the permit caption's status slot in every
   *  state, measured off screen in the caption's own font (a `<small>`
   *  under the ambient, non-monospace font) at the widest status word the
   *  three catalogs can render — `ch` is only exact for a monospace font.
   *  The first reading (allowed/denied) then lands in an equally wide box
   *  and cannot move the band row. Same pattern as VfoSurface's
   *  `--vfo-role-width` (MOR-2655). */
  let permitStatusMeasure: HTMLElement | undefined = $state();
  let permitStatusWidth = $state('0px');
  $effect(() => {
    const node = permitStatusMeasure;
    if (!node) return;
    const widest = Math.max(...PERMIT_STATUS_TEXTS.map((text) => {
      node.textContent = text;
      return node.getBoundingClientRect().width;
    }));
    // The measure node is aria-hidden and must stay empty.
    node.textContent = '';
    permitStatusWidth = `${Math.ceil(widest)}px`;
  });

  let entryContext = $derived(band === undefined ? null
    : entryRendererContext ?? fallbackEntryContext);
  const frequencyEntrySeat = createFrequencyEntryRendererSeat(() => ({
    context: entryContext,
    view: {
      label: 'FREQ', draft: entryText, validation: entryValidation,
      boundsAvailable: boundsKnown, interpretedHz,
      inputAvailable: entryAuthorityAvailable && frequencyEntryEnabled && receiverKnown && boundsKnown,
      submitAvailable: entryReady,
      hint: entryHint, rangeText: entryRangeText,
      ...(entryUnavailableReason === undefined ? {} : { unavailableReason: entryUnavailableReason }),
      ...(entryRejectedReason === undefined ? {} : { rejectedReason: entryRejectedReason }),
    },
    setDraft: (raw) => { if (entryIsAvailable()) entryText = raw; },
    submit: commitFrequency,
    cancel: cancelEntry,
    handleKeyDown: handleEntryKeydown,
  }));
  onDestroy(() => {
    bandChoiceSeat.destroy();
    frequencyEntrySeat.destroy();
  });

  function entryIsAvailable(): boolean {
    const currentBand = view?.band;
    return entryRendererContext !== null && frequencyEntryEnabled && view?.activeReceiver.status === 'known'
      && currentBand !== undefined
      && currentBand.tuneMinHz !== null && currentBand.tuneMaxHz !== null;
  }

  function commitFrequency(): void {
    const currentBand = view?.band;
    if (!entryIsAvailable() || currentBand?.tuneMinHz == null || currentBand.tuneMaxHz == null) return;
    const currentHz = interpretFrequencyEntry(entryText, currentBand.tuneMinHz, currentBand.tuneMaxHz, currentBand.tuneRanges);
    if (currentHz === null) return;
    onEnterFrequency?.(currentHz);
    // MOR-6382: a committed draft clears like Cancel, so the next open
    // starts empty instead of appending to the old number — and the draft
    // only reaches this line when a command is actually sent. A draft that
    // parses to nothing (out of envelope, or in a gap between ranges) is
    // kept — now with its reason — so it can be corrected.
    entryText = '';
  }

  function cancelEntry(): void {
    entryText = '';
  }

  function handleEntryKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter') {
      event.preventDefault();
      event.stopPropagation();
      commitFrequency();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      cancelEntry();
      if (event.currentTarget instanceof HTMLElement) event.currentTarget.blur();
    }
  }
</script>

{#snippet externalChoice()}
  {#if finiteAppearance}
    {#key rendererContext}{#key finiteAppearance.choice}<ControlInstrumentRendererHost
      seat={bandChoiceSeat} renderer={finiteAppearance.choice}
    />{/key}{/key}
  {/if}
{/snippet}

{#snippet bandChoice(compact = false)}
  {#if band?.bandChoices.length}
    {#if compact}
      {@const copyId = nextCompactCopyId()}
      <div role="group" aria-label="Band select" data-testid="band-choices-compact">
        {#each band.bandChoices as choice, index (choice.name)}
          {@const permit = defaultPermitLabel(choice)}
          {@const descriptionId = `${copyId}-permit-${index}`}
          <HardwareButton
            active={bandChoiceBehavior.isSelected(choice.name)}
            disabled={!bandChoiceBehavior.available}
            indicator="edge-left"
            color="cyan"
            title={permit}
            describedBy={descriptionId}
            onclick={() => bandChoiceBehavior.invoke(choice.name)}
          >{choice.name}</HardwareButton>
          <span id={descriptionId} class="visually-hidden" data-default-permit={choice.defaultHzTxPermit.status}>
            {permit}
          </span>
        {/each}
      </div>
    {:else if finiteAppearance}{@render externalChoice()}{:else}
      <div
        class="band-row" role="group" aria-label="Band select" data-testid="band-choices"
        style:--band-permit-status-width={permitStatusWidth}
      >
        <small class="permit-status-measure" bind:this={permitStatusMeasure} aria-hidden="true"></small>
        {#each band.bandChoices as choice (choice.name)}
          <button
            type="button" class="band-choice" data-testid={`band-choice-${choice.name}`}
            data-default-permit={choice.defaultHzTxPermit.status}
            aria-label={`${choice.name} — ${defaultPermitLabel(choice)}`}
            aria-pressed={bandChoiceBehavior.isSelected(choice.name)}
            disabled={!bandChoiceBehavior.available}
            onclick={() => bandChoiceBehavior.invoke(choice.name)}
          >{choice.name}{#if showPermitCaption}<small
            data-testid={`band-choice-permit-${choice.name}`}
          >{defaultPermitPrefix(choice)}<span class="permit-status">{defaultPermitStatus(choice)}</span></small>{/if}</button>
        {/each}
      </div>
    {/if}
  {/if}
{/snippet}

{#snippet frequencyEntry()}
  {#if band}
    {#key entryContext}{#key entryRenderer}<ControlInstrumentRendererHost
      seat={frequencyEntrySeat} renderer={entryRenderer ?? BandFrequencyEntry}
    />{/key}{/key}
  {/if}
{/snippet}

{@render children({ bandChoice, frequencyEntry, cancelFrequencyEntry: cancelEntry })}

<style>
  .band-row { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.5rem; margin: 0; }
  /* MOR-2684: the status slot is reserved at the measured widest catalog
     status word (see `permitStatusWidth`), so an unread permit (empty slot)
     and any known verdict share ONE width and the band row never moves. */
  .permit-status { display: inline-block; min-width: var(--band-permit-status-width); }
  .permit-status-measure { position: absolute; visibility: hidden; pointer-events: none; white-space: nowrap; }
  .band-choice[aria-pressed='true'] { font-weight: 700; }
  button:disabled { cursor: not-allowed; }
  .visually-hidden {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }
</style>

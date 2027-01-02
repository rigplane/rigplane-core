<script lang="ts">
  import type { FiniteControlAppearance, FiniteRendererContext } from '../../../primitives/control-instruments/control-instrument-renderer.svelte';
  import type { CommandScalarFeedback } from '../../../primitives/scalar/continuous-scalar.svelte';
  import FilterInstrumentHost from '../../FilterInstrumentHost.svelte';
  import FilterSurface from '../../FilterSurface.svelte';
  import type { FilterFiniteChoiceValue, FilterInstrumentHandles } from '../../filter-instruments';
  import type { RadioViewModel } from '../../radio-view-model';

  interface Props {
    view: RadioViewModel | null;
    presentation?: 'grouped' | 'independent' | 'standard' | 'repeated';
    renderSurface?: boolean;
    pendingFilter?: number | null;
    pendingFilterShape?: number | null;
    pendingMode?: string | null;
    pendingDataMode?: number | null;
    pendingModInput?: number | null;
    filterWidthFeedback?: Readonly<CommandScalarFeedback>;
    ifShiftFeedback?: Readonly<CommandScalarFeedback>;
    pbtInnerFeedback?: Readonly<CommandScalarFeedback>;
    pbtOuterFeedback?: Readonly<CommandScalarFeedback>;
    finiteAppearance?: FiniteControlAppearance<FilterFiniteChoiceValue>;
    rendererContext?: FiniteRendererContext | null;
    onModeChange?: (mode: string) => void;
    onFilterChange?: (filter: number) => void;
    onDataModeChange?: (mode: number) => void;
    onModInputChange?: (source: number) => void;
    onFilterWidthChange?: (width: number) => void;
    onFilterShapeChange?: (shape: number) => void;
    onIfShiftChange?: (value: number) => void;
    onPbtInnerChange?: (value: number) => void;
    onPbtOuterChange?: (value: number) => void;
    onNarrowToggle?: () => void;
    pendingNarrow?: boolean | null;
  }
  let {
    view, presentation = 'grouped', renderSurface = false,
    pendingFilter = null, pendingFilterShape = null, pendingMode = null, pendingDataMode = null, pendingModInput = null, filterWidthFeedback,
    ifShiftFeedback, pbtInnerFeedback, pbtOuterFeedback,
    finiteAppearance, rendererContext = null, onModeChange, onFilterChange,
    onDataModeChange, onModInputChange, onFilterWidthChange, onFilterShapeChange,
    onIfShiftChange, onPbtInnerChange, onPbtOuterChange, onNarrowToggle, pendingNarrow = null,
  }: Props = $props();
  let selection = $derived(finiteAppearance === undefined ? {} : { finiteAppearance, rendererContext });
</script>

{#snippet independent(handles: FilterInstrumentHandles)}
  <div data-slot="mode">{@render handles.mode()}</div>
  <div data-slot="filter">{@render handles.filter()}</div>
  <div data-slot="shape">{@render handles.shape()}</div>
  <div data-slot="data-mode">{@render handles.dataMode()}</div>
{/snippet}

<FilterInstrumentHost {view} {pendingFilter} {pendingFilterShape} {pendingMode} {pendingDataMode} {pendingModInput} {onModeChange} {onFilterChange}
  {onFilterShapeChange} {onDataModeChange} {onModInputChange} {...selection}>
  {#snippet children(handles: FilterInstrumentHandles)}
    {#if renderSurface && view !== null}
      <FilterSurface
        {view} {handles} finiteLayout={presentation === 'independent' ? independent : undefined}
        {filterWidthFeedback} {ifShiftFeedback} {pbtInnerFeedback} {pbtOuterFeedback}
        {onFilterWidthChange}
        {onIfShiftChange} {onPbtInnerChange} {onPbtOuterChange}
        {onNarrowToggle} {pendingNarrow}
      />
    {:else}
      {#key presentation}
        <section data-testid={`${presentation}-filter-composition`}>
          {#if presentation === 'standard'}
            {#if handles.standardMode}{@render handles.standardMode()}{/if}
            {#if handles.standardDataMode}{@render handles.standardDataMode()}{/if}
          {:else if presentation === 'repeated'}
            <div data-slot="mode-a">{@render handles.mode()}</div>
            <div data-slot="mode-b">{@render handles.mode()}</div>
            <div data-slot="filter-a">{@render handles.filter()}</div>
            <div data-slot="filter-b">{@render handles.filter()}</div>
            <div data-slot="shape-a">{@render handles.shape()}</div>
            <div data-slot="shape-b">{@render handles.shape()}</div>
            <div data-slot="data-mode-a">{@render handles.dataMode()}</div>
            <div data-slot="data-mode-b">{@render handles.dataMode()}</div>
            {#if handles.standardMode}
              <div data-slot="standard-mode-a">{@render handles.standardMode()}</div>
              <div data-slot="standard-mode-b">{@render handles.standardMode()}</div>
            {/if}
            {#if handles.standardDataMode}
              <div data-slot="standard-data-a">{@render handles.standardDataMode()}</div>
              <div data-slot="standard-data-b">{@render handles.standardDataMode()}</div>
            {/if}
          {:else if presentation === 'grouped'}
            {@render handles.mode()}{@render handles.filter()}{@render handles.shape()}{@render handles.dataMode()}
          {:else}
            {@render independent(handles)}
          {/if}
        </section>
      {/key}
    {/if}
  {/snippet}
</FilterInstrumentHost>

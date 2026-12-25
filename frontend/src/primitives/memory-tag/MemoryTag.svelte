<!--
  MemoryTag — the one unit that draws the radio's memory-channel tag
  (MOR-5853).

  A face hands it the tag and decides only WHERE the box sits: its chip, its
  place in the row. The unit decides WHAT is shown — the longest of the tag's
  forms that fits the width the face leaves (`memoryTagFormFor`) — and owns
  the `data-memory-tag` hook, the full text as `title`, and the clipping. No
  face shortens a tag its own way, and none lets the tag squeeze the
  frequency digits: the tag is always what gives way.

  The box keeps the FULL form's width. A hidden sizer per form sits in the
  same cell (a hugging chip, a shrink-to-fit tab), the widest one holding the
  full text, so the width measured here never depends on the form being
  drawn — a shorter form must not shrink its own box and lock itself in. A
  face may instead give the box a definite width (`flex: 1 1 0; min-width: 0`,
  a grid cell); both work.

  Everything is measured in LAYOUT pixels, never through a transformed
  rectangle: a scaled stage (the Segmentline `ScaledStage`) halves
  `getBoundingClientRect()`, while `clientWidth` and `scrollWidth` keep the
  unscaled widths the text is laid out at.

  The full form is drawn until a real measurement (server rendering, a box
  that is not laid out yet); from then on `overflow: hidden` clips anything
  that does not fit.

  MOR-5872 — the way out of the memory mode. The composition root provides
  the radio's return to the VFO (`memory-tag.ts: useMemoryTagLeave`) for a
  radio that can switch; then the label is a button that sends it. With no
  action — a radio that cannot switch, or a mount outside a composition root
  — the tag is the plain label it was.
-->
<script lang="ts">
  import type { MemoryChannelTag } from '$lib/types/state';
  import { memoryTagFormFor, useMemoryTagLeave, useMemoryTagNote } from './memory-tag';

  interface Props {
    tag: MemoryChannelTag;
    /** A label even where the radio can leave: the way back is beside it. */
    plain?: boolean;
  }

  let { tag, plain = false }: Props = $props();

  let box: HTMLSpanElement;
  /** One hidden sizer per form of the tag, in `forms` order. */
  let sizers = $state<HTMLSpanElement[]>([]);
  /** The last real measurement: the box's layout width and each form's own
   *  width, taken for the tag whose `text` it names. `null` until one. */
  let measured = $state<{
    text: string;
    box: number;
    widths: (number | undefined)[];
  } | null>(null);
  // A tag whose text the measurement was not taken for (a new channel, a
  // new name) has no widths of its own yet: it draws the full form until
  // the effect below has measured it.
  const shown = $derived(measured !== null && measured.text === tag.text
    ? memoryTagFormFor(tag, measured.widths, measured.box)
    : tag.text);
  const form = $derived(shown === tag.text ? 'full'
    : shown === tag.forms[tag.forms.length - 1] ? 'short' : 'medium');
  // The derivation builds every form from channel and name, so the full
  // text identifies the tag: a new object with the same text is no change.
  const fullText = $derived(tag.text);
  /** MOR-5872: the action behind the label, or `null` — then a plain label.
   *  Read through the provided getter, so the tag follows the capability. */
  const leaveSource = useMemoryTagLeave();
  const leave = $derived(plain ? null : leaveSource());
  const noteSource = useMemoryTagNote();
  const note = $derived(tag.selectedByRigPlane ? noteSource() : null);
  const tooltip = $derived(note === null ? tag.text : `${tag.text}\n${note}`);

  function measure(): void {
    const width = box.clientWidth;
    // A box that is not laid out (hidden, or a DOM without layout) has no
    // width to compare: what is drawn stays, and the box clips it.
    if (width <= 0) return;
    measured = {
      text: tag.text,
      box: width,
      // Each form's own intrinsic width. `scrollWidth` is never less than
      // the sizer's own box: a form narrower than the box reports the box's
      // width — and fits either way.
      widths: tag.forms.map((_form, index) => sizers[index]?.scrollWidth),
    };
  }

  $effect(() => {
    // A new tag can be wider or narrower: measure again, and observe the box.
    void fullText;
    void leave;
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(box);
    return () => observer.disconnect();
  });
</script>

<span
  class="memory-tag"
  class:has-leave={leave !== null}
  class:is-commanded={tag.selectedByRigPlane}
  bind:this={box}
>
  {#each tag.forms as candidate, index}
    <span class="memory-tag-sizer" aria-hidden="true" bind:this={sizers[index]}>{#if leave}<span class="memory-tag-arrow">↩</span>{/if}{candidate}</span>
  {/each}
  {#if leave}
    <button
      type="button"
      class="memory-tag-leave"
      title={tooltip}
      aria-label={leave.label}
      onclick={leave.run}
    >
      <span class="memory-tag-arrow" aria-hidden="true">↩</span>
      <span class="memory-tag-text" data-memory-tag data-memory-tag-form={form}>{shown}</span>
    </button>
  {:else}
    <span
      class="memory-tag-text"
      data-memory-tag
      data-memory-tag-form={form}
      title={tooltip}
    >{shown}</span>
  {/if}
</span>

<style>
  .memory-tag {
    position: relative;
    display: inline-grid;
    grid-template-columns: minmax(0, 1fr);
    min-width: 0;
    vertical-align: top;
  }
  .memory-tag-sizer,
  .memory-tag-text {
    grid-area: 1 / 1;
    white-space: nowrap;
  }
  .memory-tag-sizer {
    visibility: hidden;
    height: 0;
    overflow: hidden;
  }
  .memory-tag-text {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  /* MOR-5872: the same text span in the same cell, wrapped in a button
     that carries the click — no chrome of its own, so the tag looks as it
     did until it is pointed at. */
  .memory-tag-leave {
    grid-area: 1 / 1;
    display: block;
    min-width: 0;
    margin: 0;
    padding: 0;
    border: 0;
    background: none;
    color: inherit;
    font: inherit;
    text-align: inherit;
    appearance: none;
    cursor: pointer;
  }
  .memory-tag-leave .memory-tag-text {
    display: block;
    flex: 0 1 auto;
  }
  /* MOR-5861: the arrow makes the way back visible. Each sizer carries it
     too, so a form fits only together with its arrow. */
  .has-leave .memory-tag-leave {
    display: flex;
  }
  .memory-tag-arrow {
    flex: none;
    padding-inline-end: 0.35em;
  }
  /* Selected by RigPlane, not reported by the radio. */
  .is-commanded .memory-tag-text {
    text-decoration: underline dotted;
    text-underline-offset: 0.2em;
  }
  .memory-tag-leave:hover .memory-tag-text,
  .memory-tag-leave:focus-visible .memory-tag-text {
    text-decoration: underline;
  }
</style>

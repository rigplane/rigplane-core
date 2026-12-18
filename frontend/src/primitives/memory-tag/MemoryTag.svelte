<!--
  MemoryTag — the one unit that draws the radio's memory-channel tag
  (MOR-5853).

  A face hands it the tag and decides only WHERE the box sits: its chip, its
  place in the row. The unit decides WHAT is shown — the longest of the tag's
  forms that fits the width the face leaves (`memoryTagFormFor`) — and owns
  the `data-memory-tag` hook, the full text as `title`, and the clipping. No
  face shortens a tag its own way, and none lets the tag squeeze the
  frequency digits: the tag is always what gives way.

  The box keeps the FULL form's width. The hidden sizer holds a content-sized
  slot (a hugging chip, a shrink-to-fit tab) at the widest text, so the width
  measured here never depends on the form being drawn — a shorter form must
  not shrink its own box and lock itself in. A face may instead give the box
  a definite width (`flex: 1 1 0; min-width: 0`, a grid cell); both work.

  The full form is drawn until a real measurement (server rendering, a box
  that is not laid out yet); from then on `overflow: hidden` clips anything
  that does not fit.
-->
<script lang="ts">
  import type { MemoryChannelTag } from '$lib/types/state';
  import { memoryTagFormFor } from './memory-tag';

  interface Props {
    tag: MemoryChannelTag;
  }

  let { tag }: Props = $props();

  let box: HTMLSpanElement;
  let sizer: HTMLSpanElement;
  /** Glyphs the box holds; `null` until a real measurement. */
  let availableChars = $state<number | null>(null);
  const shown = $derived(availableChars === null ? tag.text : memoryTagFormFor(tag, availableChars));
  const form = $derived(shown === tag.text ? 'full'
    : shown === tag.forms[tag.forms.length - 1] ? 'short' : 'medium');
  // The derivation builds every form from channel and name, so the full
  // text identifies the tag: a new object with the same text is no change.
  const fullText = $derived(tag.text);

  function measure(): void {
    const width = box.getBoundingClientRect().width;
    // The glyph width is the full text's own: its content width over its
    // length. A box as wide as the full text then holds its whole length,
    // whatever the font (a proportional font's digits are not its average).
    // `scrollWidth` is a whole number of pixels and the box a fractional one
    // (146 vs 145.95 on the FTX-1): one pixel of slack keeps a box that hugs
    // the full text from losing a glyph to the rounding.
    const glyph = sizer.scrollWidth / tag.text.length;
    // A box that is not laid out (hidden, or a DOM without layout) has no
    // width to divide: what is drawn stays, and the box clips it.
    if (width <= 0 || glyph <= 0) return;
    availableChars = Math.floor((width + 1) / glyph);
  }

  $effect(() => {
    // A new tag can be wider or narrower: measure again, and observe the box.
    void fullText;
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(box);
    return () => observer.disconnect();
  });
</script>

<span class="memory-tag" bind:this={box}>
  <span class="memory-tag-sizer" aria-hidden="true" bind:this={sizer}>{tag.text}</span>
  <span
    class="memory-tag-text"
    data-memory-tag
    data-memory-tag-form={form}
    title={tag.text}
  >{shown}</span>
</span>

<style>
  .memory-tag {
    position: relative;
    display: inline-grid;
    grid-template-columns: minmax(0, 1fr);
    min-width: 0;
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
</style>

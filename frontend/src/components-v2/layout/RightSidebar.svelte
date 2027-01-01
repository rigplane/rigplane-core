<script lang="ts">
  import { untrack } from 'svelte';
  import { getCapabilities, hasCapability, hasAudioFft } from '$lib/stores/capabilities.svelte';
  import RxAudioPanel from '../panels/RxAudioPanel.svelte';
  import DspPanel from '../panels/DspPanel.svelte';
  import TxPanel from '../panels/TxPanel.svelte';
  import CwPanel from '../panels/CwPanel.svelte';
  import AudioSpectrumPanel from '../panels/audio-scope/AudioSpectrumPanel.svelte';
  import MemoryOpenButton from '../controls/MemoryOpenButton.svelte';
  import CollapsiblePanel from '../controls/CollapsiblePanel.svelte';
  import { createDragReorder } from '$lib/drag-reorder.svelte';
  import type { SemanticSurfaceName } from '../../presentation/layouts/contract';
  import type { PanelDragOwner } from '../wiring/instrument-composition';

  type RightSidebarMode = 'all' | 'rx' | 'tx';

  interface Props {
    mode?: RightSidebarMode;
    /** MOR-1065: a layout whose TX presentation is owned by the semantic RX/TX
     *  surface suppresses the legacy TX panel, so no layout ships two PTT
     *  affordances at once. Scoped to the TX panel — CW is unaffected. */
    hideTxPanel?: boolean;
    /** MOR-1364 (v3-rework S6-pre) — the same manifest-driven suppression
     *  channel LeftSidebar carries, and it MUST be wired on both sides:
     *  `rx-audio`, `dsp` and `cw` live in both sidebars and a cross-sidebar
     *  drag moves them freely, so a one-sided suppression would leave the
     *  retired twin reachable. See LeftSidebar for the full doctrine (manifest
     *  not plan; safe only while `zoned()` degrades to bare; `hideTxPanel`
     *  stays separate for R9). */
    declared?: ReadonlySet<SemanticSurfaceName>;
    dragOwner?: PanelDragOwner;
  }

  let {
    mode = 'all', hideTxPanel = false, declared = new Set<SemanticSurfaceName>(), dragOwner,
  }: Props = $props();

  let showRx = $derived(mode === 'all' || mode === 'rx');
  let showTx = $derived(mode === 'all' || mode === 'tx');

  // --- Panel reorder (shared logic) ---
  const drag = untrack(() => dragOwner ?? createDragReorder({
    storageKey: 'rigplane:right-panel-order',
    defaults: ['rx-audio', 'audio-scope', 'dsp', 'tx', 'cw', 'memory'],
    containerSelector: '.right-sidebar',
  }));
</script>

<aside
  class="right-sidebar" class:shared-drag-owner={dragOwner !== undefined}
  class:cross-drop-target={drag.isDropTarget}
>
  {#if showRx && drag.order.includes('rx-audio') && !declared.has('rxAudio')}
    <CollapsiblePanel title="RX AUDIO" panelId="rx-audio" draggable onDragStart={drag.handleDragStart} style={drag.dragStyle('rx-audio')}>
      <RxAudioPanel />
    </CollapsiblePanel>
  {/if}

  {#if showRx && drag.order.includes('audio-scope') && hasAudioFft()}
    <CollapsiblePanel title="AUDIO SCOPE" panelId="audio-scope" draggable onDragStart={drag.handleDragStart} style={drag.dragStyle('audio-scope')}>
      <AudioSpectrumPanel />
    </CollapsiblePanel>
  {/if}

  {#if showRx && drag.order.includes('dsp') && !declared.has('dsp') && getCapabilities()?.receiveOnly !== true}
    <CollapsiblePanel title="DSP" panelId="dsp" draggable onDragStart={drag.handleDragStart} style={drag.dragStyle('dsp')}>
      <DspPanel />
    </CollapsiblePanel>
  {/if}

  {#if showTx && !hideTxPanel && drag.order.includes('tx')}
    <CollapsiblePanel title="TX" panelId="tx" draggable onDragStart={drag.handleDragStart} style={drag.dragStyle('tx')}>
      <TxPanel />
    </CollapsiblePanel>
  {/if}

  {#if showTx && drag.order.includes('cw') && hasCapability('cw') && !declared.has('cwKeyer')}
    <CollapsiblePanel title="CW" panelId="cw" draggable onDragStart={drag.handleDragStart} style={drag.dragStyle('cw')}>
      <CwPanel />
    </CollapsiblePanel>
  {/if}

  <!-- MOR-7061: a stored channel exists to be tuned to, which a receive-only radio refuses. -->
  {#if drag.order.includes('memory') && !declared.has('memory') && getCapabilities()?.receiveOnly !== true}
    <CollapsiblePanel title="MEMORY" panelId="memory" draggable onDragStart={drag.handleDragStart} style={drag.dragStyle('memory')}>
      <!-- MOR-6204: the panel no longer lists channels — it opens the one
           Memory window through the shared opener. -->
      <MemoryOpenButton />
    </CollapsiblePanel>
  {/if}

</aside>

<style>
  .right-sidebar {
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-width: 0;
    padding: 6px 6px 16px;
    width: 100%;
    box-sizing: border-box;
  }

  .right-sidebar.cross-drop-target {
    outline: 2px solid #4af;
    outline-offset: -2px;
  }

  .right-sidebar.shared-drag-owner { display: contents; }
</style>

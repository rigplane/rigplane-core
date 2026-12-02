<!--
  Test fixture (MOR-1059). Stands in for the selected presentation in
  App-level composition tests. `{#key skinId}` makes every skin change a
  genuine subtree destroy/recreate, so a test can tell "the presentation was
  replaced" apart from "a prop changed".
-->
<script lang="ts">
  import type { InstrumentComposition } from '../components-v2/wiring/instrument-composition';

  let { skinId = 'desktop-v2', instruments }: { skinId?: string; instruments?: InstrumentComposition } = $props();
</script>

{#key skinId}
  <div class="layout-stub" data-skin={skinId}>
    {@render instruments?.vfo('standard', true)}
  </div>
{/key}

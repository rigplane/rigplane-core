<!--
  TuningStepDriver — the one automatic tuning step of the page (MOR-7236).
  App.svelte mounts it beside the presentation, so every layout has it and a
  layout change neither moves the step nor sends anything.
-->
<script lang="ts">
  import { runtime } from '$lib/runtime';
  import { driveAutoStep } from '$lib/stores/tuning.svelte';

  let receiver = $derived(runtime.state?.active === 'SUB' ? runtime.state.sub : runtime.state?.main);
  let mode = $derived(receiver?.mode ?? '');
  let freqHz = $derived(receiver?.freqHz ?? 0);

  $effect(() => driveAutoStep(mode, freqHz));
</script>

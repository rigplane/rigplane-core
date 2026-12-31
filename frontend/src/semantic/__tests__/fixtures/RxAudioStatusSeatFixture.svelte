<!-- Test-only seat for the screen-reader status line: RadioLayout renders
     the host's `monitorStatus` snippet inside `.sr-only`; this fixture
     stands in for that seat so the line's text is pinned behaviourally. -->
<script lang="ts">
  import RxAudioInstrumentHost from '../../RxAudioInstrumentHost.svelte';
  import type { RadioViewModel } from '../../radio-view-model';
  import type {
    RxAudioAuthorityPublication, SubscribeRxAudioAuthority,
  } from '../../rx-audio-instruments';

  let { view, publication, subscribeControlAuthority }: {
    view: RadioViewModel;
    publication: RxAudioAuthorityPublication;
    subscribeControlAuthority: SubscribeRxAudioAuthority;
  } = $props();
  let presentation = $derived({ ...publication, rxAudio: view.rxAudio });
</script>

<RxAudioInstrumentHost {presentation} {subscribeControlAuthority}>
  {#snippet children(handles)}
    {#if handles.monitorStatus}{@render handles.monitorStatus()}{/if}
  {/snippet}
</RxAudioInstrumentHost>

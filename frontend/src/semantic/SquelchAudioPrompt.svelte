<script lang="ts">
  import { t } from '$lib/i18n';
  import type { SquelchAudioPublic, SquelchAudioRefusal } from '$lib/types/state';

  let { status, enable }: {
    status?: SquelchAudioPublic | null;
    enable: () => Promise<SquelchAudioRefusal | null>;
  } = $props();

  let pending = $state(false);
  let refusal = $state<SquelchAudioRefusal | null>(null);
  let menuPath = $derived(
    status?.mode === 'radio_setting' && status.outputFollowsSquelch === false
      && typeof status.menuPath === 'string' && status.menuPath
      ? status.menuPath : null,
  );

  async function requestEnable() {
    if (pending || menuPath === null) return;
    pending = true;
    refusal = null;
    try {
      refusal = await enable();
    } catch {
      refusal = 'request_failed';
    } finally {
      pending = false;
    }
  }
</script>

{#if menuPath}
  <p>
    {t('core.rxAudio.squelchOff', { menuPath })}
    <button type="button" disabled={pending} onclick={requestEnable}>
      {t('core.rxAudio.squelchEnable')}
    </button>
  </p>
{/if}
{#if refusal && status?.mode === 'radio_setting' && status.outputFollowsSquelch !== true}
  <p role="alert" data-refusal={refusal}>{t('core.rxAudio.squelchRefused')}</p>
{/if}

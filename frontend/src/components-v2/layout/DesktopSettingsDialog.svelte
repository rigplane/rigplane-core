<!--
  MOR-6325 — the desktop Settings dialog rebuilt like the program's Settings
  window: a section menu on the left, one page at a time, cards with a
  heading, rows of title + hint + control.

  Scope: this desktop dialog only. The phone layout, the main radio screen
  and the skins are not touched.

  The controls inside the preference components do exactly what they did:
  the same stores, the same calls, the same confirmation before reset, the
  same guarded (not natively disabled) behaviour. The radio page renders the
  existing panels as they are — it gets its own approved picture later.
-->
<script lang="ts">
  import { onMount, type Snippet } from 'svelte';
  import { t } from '$lib/i18n';
  import { readHostDeclaration } from '$lib/local-extensions/host-ui';
  import UiDialog from '../ui/UiDialog.svelte';
  import UiButton from '../ui/UiButton.svelte';
  import UiMenu from '../ui/UiMenu.svelte';
  import TxMicProcessingControl from '../controls/TxMicProcessingControl.svelte';
  import TxInputDeviceControl from '../controls/TxInputDeviceControl.svelte';
  import LanguageSelector from '../controls/LanguageSelector.svelte';
  import WorkspaceSettingsPanel from '../controls/WorkspaceSettingsPanel.svelte';
  import WorkspaceImportExport from '../controls/WorkspaceImportExport.svelte';
  import SpectrumPreferences from '../controls/SpectrumPreferences.svelte';
  import type { SkinId } from '../../skins/registry';

  export type SettingsSection = 'transmit' | 'appearance' | 'radio';

  interface Props {
    skinId?: SkinId;
    /** The Operating group below exists while a radio control has no main-screen home. */
    hasRadioControls: boolean;
    initialSection?: SettingsSection;
    /** The tx-audio intent: land on the Transmit page with focus there. */
    focusSectionTitle?: boolean;
    /** The radio-controls page, rendered as it is (today's panels). */
    radioControls?: Snippet;
    returnFocus?: HTMLElement | null;
    onClose: () => void;
  }

  let {
    skinId = 'desktop-v2',
    hasRadioControls,
    initialSection = 'transmit',
    focusSectionTitle = false,
    radioControls,
    returnFocus = null,
    onClose,
  }: Props = $props();

  const hostDeclaration = readHostDeclaration();
  const showLanguage = !hostDeclaration.language;

  const SECTION_IDS: SettingsSection[] = $derived(
    hasRadioControls ? ['transmit', 'appearance', 'radio'] : ['transmit', 'appearance'],
  );

  function sectionLabel(id: SettingsSection): string {
    return t(
      id === 'transmit'
        ? 'core.settings.section.transmit'
        : id === 'appearance'
          ? 'core.settings.section.appearance'
          : 'core.settings.section.radioControls',
    );
  }

  let section = $state<SettingsSection>(
    initialSection === 'radio' && !hasRadioControls ? 'transmit' : initialSection,
  );
  // The menu moves above the page on a narrow dialog, as the program does.
  let narrow = $state(false);
  let menuOpen = $state(false);
  let menuButton: HTMLElement | undefined = $state();
  let pageTitle: HTMLElement | undefined = $state();

  const title = $derived(`RigPlane / ${t('core.settings.dialogLabel')}`);
  const menuItems = $derived(
    SECTION_IDS.map((id) => ({ id, label: sectionLabel(id) })),
  );

  onMount(() => {
    let stopQuery: (() => void) | undefined;
    const query = typeof window.matchMedia === 'function'
      ? window.matchMedia('(max-width: 700px)')
      : null;
    if (query) {
      narrow = query.matches;
      const update = (event: MediaQueryListEvent): void => {
        narrow = event.matches;
      };
      query.addEventListener('change', update);
      stopQuery = () => query.removeEventListener('change', update);
    }

    // UiDialog's autofocus (a microtask) lands on the first menu item;
    // the tx-audio intent moves it on to the page title instead.
    const timer = focusSectionTitle
      ? window.setTimeout(() => pageTitle?.focus({ preventScroll: false }), 0)
      : undefined;
    return () => {
      stopQuery?.();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  });

  function choose(next: SettingsSection): void {
    section = next;
    menuOpen = false;
    pageTitle?.focus({ preventScroll: true });
    pageTitle?.scrollIntoView?.({ block: 'start' });
  }
</script>

<UiDialog open xwide title={title} {returnFocus} {onClose}>
  <div class="st-dialog" data-testid="settings-dialog">
    {#if narrow}
      <div class="st-menu-narrow">
        <UiButton
          testid="settings-section-button"
          haspopupDialog
          expanded={menuOpen}
          onclick={(event) => {
            menuButton = event.currentTarget as HTMLElement;
            menuOpen = true;
          }}
        >
          {#snippet children()}<span>{sectionLabel(section)}</span><span aria-hidden="true">▾</span>{/snippet}
        </UiButton>
        <UiMenu
          open={menuOpen}
          label={t('core.settings.title')}
          items={menuItems}
          returnFocus={menuButton}
          onAction={(id) => choose(id as SettingsSection)}
          onClose={() => (menuOpen = false)}
        />
      </div>
    {:else}
      <nav class="st-menu" aria-label={t('core.settings.title')} data-testid="settings-menu">
        {#each SECTION_IDS as id (id)}
          {#if id === 'radio'}
            <div class="st-menu-separator" aria-hidden="true"></div>
          {/if}
          <button
            type="button"
            class="st-menu-item ui-focus-ring"
            class:is-chosen={section === id}
            aria-current={section === id ? 'true' : undefined}
            data-testid={`settings-section-${id}`}
            onclick={() => choose(id)}
          >{sectionLabel(id)}</button>
        {/each}
      </nav>
    {/if}
    <div class="st-page" data-testid="settings-page">
      <h2
        class="st-page-title ui-focus-ring"
        tabindex="-1"
        data-testid="settings-page-title"
        bind:this={pageTitle}
      >{sectionLabel(section)}</h2>
      {#if section === 'transmit'}
        <section
          class="st-cards"
          id="settings-tx-audio"
          data-testid="settings-page-transmit"
          aria-label={sectionLabel('transmit')}
        >
          <section class="st-card" aria-labelledby="settings-card-mic">
            <h3 class="st-card-title" id="settings-card-mic">{t('core.txMic.processing.label')}</h3>
            <TxMicProcessingControl bare />
          </section>
          <section class="st-card" aria-labelledby="settings-card-tx-input">
            <h3 class="st-card-title" id="settings-card-tx-input">{t('core.txMic.inputDevice.label')}</h3>
            <TxInputDeviceControl bare />
            <p class="st-hint">{t('core.settings.transmit.levelsHint')}</p>
          </section>
        </section>
      {:else if section === 'appearance'}
        <div class="st-cards" data-testid="settings-page-appearance">
          {#if showLanguage}
            <section class="st-card" aria-labelledby="settings-card-language">
              <h3 class="st-card-title" id="settings-card-language">{t('core.settings.language.label')}</h3>
              <LanguageSelector />
            </section>
          {/if}
          <section class="st-card" aria-labelledby="settings-card-workspace">
            <h3 class="st-card-title" id="settings-card-workspace">{t('core.settings.workspace.title')}</h3>
            <WorkspaceSettingsPanel {skinId} />
            <WorkspaceImportExport />
          </section>
          <SpectrumPreferences />
        </div>
      {:else}
        <div class="st-cards" data-testid="settings-page-radio">
          {@render radioControls?.()}
        </div>
      {/if}
    </div>
  </div>
</UiDialog>

<style>
  .st-dialog {
    display: grid;
    grid-template-columns: 232px minmax(0, 1fr);
    gap: var(--ui-pad);
    min-width: 0;
  }

  .st-menu {
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }

  .st-menu-item {
    display: flex;
    align-items: center;
    width: 100%;
    min-height: 40px;
    padding: 8px 12px;
    border: 0;
    border-radius: var(--ui-radius);
    background: transparent;
    color: var(--ui-text);
    font-size: 14px;
    font-weight: 500;
    line-height: 1.25;
    text-align: left;
    overflow-wrap: anywhere;
    cursor: pointer;
  }

  .st-menu-item:hover {
    background: var(--ui-hover);
  }

  .st-menu-item.is-chosen {
    background: var(--ui-selected);
    color: var(--ui-accent);
    font-weight: 650;
  }

  .st-menu-separator {
    height: 1px;
    margin: 8px 4px;
    background: var(--ui-line);
  }

  .st-menu-narrow {
    display: flex;
    min-width: 0;
  }

  .st-page {
    display: flex;
    flex-direction: column;
    gap: 14px;
    min-width: 0;
  }

  .st-page-title {
    margin: 0;
    font-size: 25px;
    font-weight: 700;
    color: var(--ui-text);
    overflow-wrap: anywhere;
  }

  .st-cards {
    display: flex;
    flex-direction: column;
    gap: 14px;
    min-width: 0;
  }

  .st-card {
    display: flex;
    flex-direction: column;
    gap: 10px;
    min-width: 0;
  }

  .st-card-title {
    margin: 0;
    font-size: 19px;
    font-weight: 700;
    color: var(--ui-text);
    overflow-wrap: anywhere;
  }

  .st-hint {
    margin: 0;
    font-size: 13px;
    line-height: 1.4;
    color: var(--ui-text-soft);
  }
</style>

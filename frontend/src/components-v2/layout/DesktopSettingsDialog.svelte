<!--
  MOR-6325 — the desktop Settings dialog rebuilt like the program's Settings
  window: a section menu on the left, one page at a time, cards with a
  heading, rows of title + control. Explanations are tooltips (MOR-6159).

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
  import { List, Mic, SlidersHorizontal } from 'lucide-svelte';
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

  /** Section menu icons, as in the program's Settings window (MOR-6325 mock). */
  const SECTION_ICONS = { transmit: Mic, appearance: SlidersHorizontal, radio: List } as const;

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

  /** Where the transmit levels are, for whoever looks for them on this page (MOR-6159). */
  function sectionHint(id: SettingsSection): string | undefined {
    return id === 'transmit' ? t('core.settings.transmit.levelsHint') : undefined;
  }

  const startSection: SettingsSection =
    initialSection === 'radio' && !hasRadioControls ? 'transmit' : initialSection;
  let section = $state<SettingsSection>(startSection);
  /**
   * MOR-6325 review: every visited page stays mounted (a chosen workspace
   * import file, a reset with its Undo, a pending band-plan request with its
   * guard and its error all survive a section switch) and only hides. A
   * hidden page is inert: out of the tab order and out of the accessibility
   * tree.
   */
  let visited = $state<SettingsSection[]>([startSection]);
  const NarrowIcon = $derived(SECTION_ICONS[section]);
  // The menu moves above the page on a narrow dialog, as the program does.
  let narrow = $state(false);
  let menuOpen = $state(false);
  let menuButton: HTMLElement | undefined = $state();
  let pageTitle: HTMLElement | undefined = $state();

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
    if (!visited.includes(next)) visited = [...visited, next];
    menuOpen = false;
    pageTitle?.focus({ preventScroll: true });
    // Nearest, not start: the dialog header (title + close) scrolls with the
    // panel, so a start-aligned jump would push it out of view on short
    // viewports. Nearest leaves an already-visible title alone.
    pageTitle?.scrollIntoView?.({ block: 'nearest' });
  }
</script>

<UiDialog open xwide title={t('core.settings.dialogLabel')} {returnFocus} {onClose}>
  {#snippet mark()}
    <span class="st-brand-mark" aria-hidden="true"></span><span class="st-brand-name">RigPlane</span>{' / '}
  {/snippet}
  <!-- MOR-6325 review: in narrow mode the picker sits above the page in one
       column, not in a 232px first column. -->
  <div class="st-dialog" class:is-narrow={narrow} data-testid="settings-dialog">
    {#if narrow}
      <div class="st-menu-narrow">
        <UiButton
          testid="settings-section-button"
          title={sectionHint(section)}
          haspopupDialog
          expanded={menuOpen}
          onclick={(event) => {
            menuButton = event.currentTarget as HTMLElement;
            menuOpen = true;
          }}
        >
          {#snippet children()}<NarrowIcon size={16} strokeWidth={2} aria-hidden="true" /><span>{sectionLabel(section)}</span><span aria-hidden="true">▾</span>{/snippet}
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
            title={sectionHint(id)}
            onclick={() => choose(id)}
          >{#if id === 'transmit'}<Mic size={16} strokeWidth={2} aria-hidden="true" />{:else if id === 'appearance'}<SlidersHorizontal size={16} strokeWidth={2} aria-hidden="true" />{:else}<List size={16} strokeWidth={2} aria-hidden="true" />{/if}<span>{sectionLabel(id)}</span></button>
        {/each}
      </nav>
    {/if}
    <div class="st-page" data-testid="settings-page">
      <h2
        class="st-page-title ui-focus-ring"
        tabindex="-1"
        data-testid="settings-page-title"
        title={sectionHint(section)}
        bind:this={pageTitle}
      >{sectionLabel(section)}</h2>
      {#if visited.includes('transmit')}
        <section
          class="st-cards"
          id="settings-tx-audio"
          data-testid="settings-page-transmit"
          aria-label={sectionLabel('transmit')}
          hidden={section !== 'transmit'}
          {...(section !== 'transmit' ? { inert: true } : {})}
        >
          <section class="st-card" aria-labelledby="settings-card-mic">
            <h3 class="st-card-title" id="settings-card-mic">{t('core.txMic.processing.label')}</h3>
            <TxMicProcessingControl bare />
          </section>
          <section class="st-card" data-testid="settings-card-tx-input" aria-labelledby="settings-card-tx-input">
            <h3 class="st-card-title" id="settings-card-tx-input" title={t('core.txMic.inputDevice.help')}>{t('core.txMic.inputDevice.label')}</h3>
            <TxInputDeviceControl bare />
          </section>
        </section>
      {/if}
      {#if visited.includes('appearance')}
        <div
          class="st-cards"
          data-testid="settings-page-appearance"
          hidden={section !== 'appearance'}
          {...(section !== 'appearance' ? { inert: true } : {})}
        >
          {#if showLanguage}
            <section class="st-card" aria-labelledby="settings-card-language">
              <h3 class="st-card-title" id="settings-card-language" title={t('core.settings.language.srHint')}>{t('core.settings.language.label')}</h3>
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
      {/if}
      {#if visited.includes('radio')}
        <div
          class="st-cards"
          data-testid="settings-page-radio"
          hidden={section !== 'radio'}
          {...(section !== 'radio' ? { inert: true } : {})}
        >
          {@render radioControls?.()}
        </div>
      {/if}
    </div>
  </div>
</UiDialog>

<style>
  .st-brand-mark {
    display: inline-block;
    width: 20px;
    height: 20px;
    margin-inline-end: 8px;
    vertical-align: middle;
    background-color: var(--ui-accent);
    mask: url('/brand/mark-mono.svg') center / contain no-repeat;
  }

  .st-brand-name {
    color: var(--ui-accent);
  }

  .st-dialog {
    display: grid;
    grid-template-columns: 232px minmax(0, 1fr);
    gap: var(--ui-pad);
    min-width: 0;
  }

  .st-dialog.is-narrow {
    grid-template-columns: minmax(0, 1fr);
  }

  /* Kept-mounted pages hide instead of unmounting; the author display wins
     over the UA [hidden] rule, so this restates it. */
  .st-cards[hidden] {
    display: none;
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
    gap: 10px;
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

  .st-menu-item :global(svg) {
    flex: none;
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
    container-type: inline-size;
    container-name: settings-page;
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

  /* MOR-6325 third pass: every group is a card — a box with a header strip
     and no inner gap; the rows inside the control components carry their own
     padding and the lines between them. */
  .st-card {
    min-width: 0;
    border: 1px solid var(--ui-line);
    border-radius: var(--ui-radius);
    background: var(--ui-surface);
    overflow: clip;
  }

  .st-card-title {
    margin: 0;
    background: var(--ui-surface-soft);
    padding: 14px 18px;
    font-size: 19px;
    font-weight: 700;
    color: var(--ui-text);
    overflow-wrap: anywhere;
  }
</style>

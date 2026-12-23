<script lang="ts">
  /**
   * Compact language picker for the Core Settings modal (RP-ML-004).
   *
   * Design constraints (see issue #1522 and strategy glossary §5.4):
   *   - Operational, not marketing: a quiet inline label + native <select>.
   *     No flags, no marketing copy, no animation.
   *   - The selector's own labels resolve through the i18n runtime so the
   *     control reflects the language the user is about to leave.
   *   - The option list is derived from `SUPPORTED_LOCALES`, not a hardcoded
   *     array — a translator adding `frontend/src/lib/i18n/locales/<bcp47>.json`
   *     and registering it in the runtime barrel surfaces here automatically.
   *   - Option labels use the locale's own endonym ("English", "日本語")
   *     because that is the universally legible cue across all locales.
   *   - The pseudo-locale `qps-ploc` is selectable but clearly tagged as
   *     "developer pseudo-locale" so contributors do not confuse it with a
   *     real translation.
   *   - Persistence, browser-locale fallback, and the unsupported-locale
   *     guard already live in `$lib/i18n/store.svelte.ts`. This component
   *     only reads and writes through that store.
   */
  import { getLocale, setLocale, SUPPORTED_LOCALES, t } from '$lib/i18n';
  import { PSEUDO_LOCALE, type LocaleCode } from '$lib/i18n';
  import { readHostDeclaration } from '$lib/local-extensions/host-ui';
  import UiSelect, { type UiSelectOption } from '../ui/UiSelect.svelte';
  const hostDeclaration = readHostDeclaration();

  /**
   * Endonym lookup. Kept small and explicit because endonyms are static
   * cultural data — they do not change per release and never need
   * translation. A community-contributed locale that lacks an entry here
   * falls back to its BCP-47 code, which is the most honest signal we can
   * surface until the contributor updates this table.
   *
   * Keep this list ASCII-sortable on the locale code so future contributors
   * know where to insert a new row.
   */
  const ENDONYMS: Record<string, string> = {
    'en-US': 'English',
    'ja-JP': '日本語',
    'ru-RU': 'Русский',
    // qps-ploc gets its label assembled at render time so the
    // "developer pseudo-locale" suffix follows the active locale.
    'qps-ploc': 'qps-ploc',
  };

  function formatOptionLabel(code: LocaleCode): string {
    if (code === PSEUDO_LOCALE) {
      const suffix = t('core.settings.language.devLocaleSuffix');
      return `${ENDONYMS[code]} — ${suffix}`;
    }
    return ENDONYMS[code] ?? code;
  }

  // Reactive view of the current locale. Reading getLocale() inside a
  // $derived expression subscribes us to the Svelte 5 rune in the store.
  const current = $derived<LocaleCode>(getLocale());

  // Labels resolved through the runtime so they re-render on locale change.
  const labelText = $derived(t('core.settings.language.label'));
  const chooseText = $derived(t('core.settings.language.choose'));
  const srHintText = $derived(t('core.settings.language.srHint'));
  // MOR-6325: the dialog card carries the heading; the card shows the hint
  // and the control under it (build point 1), so no visible row label here.
  const options = $derived<UiSelectOption[]>(
    SUPPORTED_LOCALES.map((code) => ({ value: code, label: formatOptionLabel(code) })),
  );

  function handleChange(value: string): void {
    // The store already rejects unsupported codes; this is belt-and-braces
    // against a future DOM contributor wiring a stray <option>.
    if ((SUPPORTED_LOCALES as readonly string[]).includes(value)) {
      setLocale(value as LocaleCode);
    }
  }
</script>

{#if !hostDeclaration.language}
<!-- MOR-6325: the card heading already names this row (build point 1), so the
     row shows the hint on the left and the control in the fixed right column. -->
<div class="language-selector" data-testid="language-selector">
  <div class="lang-row">
    <p class="lang-hint" data-testid="language-hint">{srHintText}</p>
    <div class="lang-control">
      <UiSelect
        ariaLabel={chooseText}
        title={chooseText}
        options={options}
        value={current}
        testid="language-select"
        onchange={handleChange}
      />
    </div>
  </div>
</div>
{/if}

<style>
  .language-selector {
    min-width: 0;
  }

  .lang-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(200px, 38%);
    gap: 4px 16px;
    align-items: center;
    min-width: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }

  .lang-control {
    min-width: 0;
  }

  .lang-hint {
    margin: 0;
    font-size: 13px;
    line-height: 1.4;
    color: var(--ui-text-soft);
  }

  @container settings-page (max-width: 600px) {
    .lang-row {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>

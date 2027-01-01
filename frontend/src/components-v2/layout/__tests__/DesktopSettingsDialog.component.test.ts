/**
 * MOR-6325 — the desktop Settings dialog rebuilt like the program's Settings
 * window: a section menu on the left, one page at a time, cards with a
 * heading, rows of title + control; explanations are tooltips (MOR-6159).
 *
 * RED first: `DesktopSettingsDialog.svelte` does not exist yet, so every
 * test below fails. The dialog mounts the REAL preference controls (the same
 * stores and calls as today), so the file drives them with the same fakes
 * the controls' own tests use.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, tick, unmount } from 'svelte';
import enUS from '$lib/i18n/locales/en-US.json' with { type: 'json' };
import ruRU from '$lib/i18n/locales/ru-RU.json' with { type: 'json' };
import jaJP from '$lib/i18n/locales/ja-JP.json' with { type: 'json' };
import DesktopSettingsDialog from '../DesktopSettingsDialog.svelte';
import { initWorkspaceStore } from '../../../presentation/workspace/store.svelte';
import bandPlanGoldens from '../../../components/spectrum/__tests__/fixtures/band-plan-responses.json' with { type: 'json' };

class FakeStorage {
  readonly map = new Map<string, string>();
  getItem(key: string): string | null {
    return this.map.has(key) ? this.map.get(key)! : null;
  }
  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }
}

const LAPTOP = { kind: 'audioinput', deviceId: 'laptop-mic', label: 'Laptop Microphone' };
const CABLE = {
  kind: 'audioinput', deviceId: 'cable-out', label: 'CABLE Output (VB-Audio Virtual Cable)',
};

function installMedia(): void {
  const listed = [LAPTOP, CABLE];
  Object.defineProperty(globalThis.navigator, 'mediaDevices', {
    value: {
      enumerateDevices: async () =>
        listed.map((entry) => ({ ...entry, groupId: 'g1', toJSON: () => ({}) })),
      addEventListener: () => {},
      removeEventListener: () => {},
    },
    configurable: true,
  });
}

function serveBandPlan(): void {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok: true, json: async () => bandPlanGoldens.config.US }) as Response),
  );
}

type DialogProps = {
  hasRadioControls?: boolean;
  initialSection?: 'transmit' | 'appearance' | 'radio';
  focusSectionTitle?: boolean;
};

let target: HTMLDivElement;
let mounted: ReturnType<typeof mount> | null = null;
let onClose: ReturnType<typeof vi.fn<() => void>>;

function open(props: DialogProps = {}): void {
  const radioControls = createRawSnippet(() => ({
    render: () => `<div data-testid="stub-radio-controls">stub radio panels</div>`,
  }));
  mounted = mount(DesktopSettingsDialog, {
    target,
    props: {
      skinId: 'desktop-v2',
      hasRadioControls: false,
      initialSection: 'transmit',
      focusSectionTitle: false,
      radioControls,
      onClose,
      ...props,
    },
  });
  flushSync();
}

function menuButtons(): HTMLButtonElement[] {
  return [
    ...target.querySelectorAll<HTMLButtonElement>('.st-menu [role="button"], .st-menu button'),
  ];
}

function menuNames(): string[] {
  return menuButtons().map((button) => button.textContent?.trim() ?? '');
}

function pageTitle(): string | null {
  return target.querySelector('.st-page-title')?.textContent?.trim() ?? null;
}

function cardHeadings(): string[] {
  // One page at a time: hidden (kept-mounted) pages are still in the DOM,
  // but their headings are not on screen.
  return [...target.querySelectorAll('.st-card-title, .sp-card-title')]
    .filter((heading) => !(heading as HTMLElement).closest('[hidden]'))
    .map((heading) => heading.textContent?.trim() ?? '');
}

function stubMatchMedia(matches: boolean): void {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches, media: query,
    addEventListener: () => {}, removeEventListener: () => {},
  }));
}

beforeEach(() => {
  localStorage.clear();
  installMedia();
  serveBandPlan();
  initWorkspaceStore(new FakeStorage());
  target = document.createElement('div');
  document.body.appendChild(target);
  onClose = vi.fn();
});

afterEach(() => {
  if (mounted) unmount(mounted);
  mounted = null;
  target.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('DesktopSettingsDialog (MOR-6325)', () => {
  it('opens as RigPlane / Settings with a close cross', () => {
    open();

    const dialog = target.querySelector('[role="dialog"]');
    // The shared dialog names itself through its heading, not an aria-label.
    expect(dialog?.querySelector('h1')?.textContent).toBe('RigPlane / Settings');
    expect(target.querySelector('[data-testid="ui-dialog-close"]')).not.toBeNull();
  });

  it('places the decorative RigPlane mark before the brand name in the dialog heading', () => {
    open();

    const dialog = target.querySelector('[role="dialog"]')!;
    const heading = dialog.querySelector('h1')!;
    const brand = heading.querySelector('.st-brand-name');
    const mark = brand?.previousElementSibling;
    expect(mark?.classList.contains('st-brand-mark')).toBe(true);
    expect(mark?.getAttribute('aria-hidden')).toBe('true');
    expect(brand?.textContent).toBe('RigPlane');
    expect(document.getElementById(dialog.getAttribute('aria-labelledby') ?? '')).toBe(heading);
    expect(heading.textContent).toBe('RigPlane / Settings');
  });

  it('the menu lists Transmit then Appearance and tuning, the first one chosen', () => {
    open();

    expect(menuNames()).toEqual(['Transmit', 'Appearance and tuning']);
    const [first, second] = menuButtons();
    expect(first.getAttribute('aria-current')).toBe('true');
    expect(second.hasAttribute('aria-current')).toBe(false);
    expect(pageTitle()).toBe('Transmit');
    // One page at a time: the appearance cards are not on screen yet.
    expect(cardHeadings()).toEqual(['Microphone processing', 'TX input device']);
  });

  it('choosing a menu item shows its page with its title above the cards', async () => {
    open();

    menuButtons()[1].click();
    flushSync();
    await tick();

    expect(menuButtons()[1].getAttribute('aria-current')).toBe('true');
    expect(menuButtons()[0].hasAttribute('aria-current')).toBe(false);
    expect(pageTitle()).toBe('Appearance and tuning');
    expect(cardHeadings()).toEqual([
      'Language',
      'Workspace',
      'Tuning step',
      'Spectrum and waterfall',
      '3D spectrum detail',
    ]);
  });

  it('the radio page renders only when it has controls, behind a separator', async () => {
    open({ hasRadioControls: true });

    expect(menuNames()).toEqual([
      'Transmit',
      'Appearance and tuning',
      'Radio controls not on this screen',
    ]);
    expect(target.querySelector('.st-menu-separator')).not.toBeNull();

    menuButtons()[2].click();
    flushSync();
    await tick();

    expect(pageTitle()).toBe('Radio controls not on this screen');
    // Today's content, unchanged: the existing panels render as they are.
    expect(target.querySelector('[data-testid="stub-radio-controls"]')?.textContent).toContain(
      'stub radio panels',
    );
  });

  it('the Transmit page: mic choices and the TX device select, explained by tooltips', async () => {
    open();

    await vi.waitFor(() => {
      const select = target.querySelector<HTMLSelectElement>(
        '[data-testid="tx-input-device-select"]',
      );
      // The default row plus the two listed inputs.
      expect(select?.options.length).toBe(3);
    });
    flushSync();

    const mic = target.querySelector('[data-testid="tx-mic-processing"]');
    expect(mic?.querySelector('[data-testid="tx-mic-processing-raw"]')).not.toBeNull();
    expect(mic?.querySelector('[data-testid="tx-mic-processing-browser"]')).not.toBeNull();
    // MOR-6159: each choice explains itself on hover and on the focused input;
    // no explanation paragraph stands in the card.
    for (const [option, text] of [
      ['raw', 'Sends the microphone as it is'],
      ['browser', 'Can help with a noisy room'],
    ]) {
      const input = mic!.querySelector<HTMLInputElement>(`[data-testid="tx-mic-processing-${option}"]`)!;
      expect(input.title).toContain(text);
      expect(input.closest('label')?.title).toBe(input.title);
    }
    expect(target.querySelectorAll('[data-testid="settings-page-transmit"] p')).toHaveLength(0);
    // The card heading does not repeat the row: one visible heading per card.
    const micHeadings = [...target.querySelectorAll('.st-card-title, .sp-card-title')].filter(
      (heading) => heading.textContent?.trim() === 'Microphone processing',
    );
    expect(micHeadings).toHaveLength(1);

    // The whole device name shows: the select sits under the text at full width.
    const select = target.querySelector<HTMLSelectElement>(
      '[data-testid="tx-input-device-select"]',
    )!;
    expect(select.getAttribute('aria-label')).toBe('TX input device');
    expect([...select.options].map((option) => option.textContent)).toContain(
      'CABLE Output (VB-Audio Virtual Cable)',
    );
    expect(select.title).toContain('choose the virtual audio cable');
    // Where the levels are: a tooltip of the Transmit section key and title.
    const levels = 'RF power and mic gain are in the TX panel.';
    expect(menuButtons()[0].title).toBe(levels);
    expect(target.querySelector<HTMLElement>('.st-page-title')?.title).toBe(levels);
    expect(target.textContent).not.toContain(levels);
  });

  it('the Appearance page: language, workspace rows, file button and folded 3D detail', async () => {
    open({ initialSection: 'appearance' });

    // Language: the control under the heading, explained by its tooltip.
    const language = target.querySelector('[data-testid="language-selector"]')!;
    expect(language.querySelector('[data-testid="language-select"]')).not.toBeNull();
    expect(language.querySelector<HTMLSelectElement>('[data-testid="language-select"]')?.title)
      .toContain('Selecting a language updates the UI immediately');
    expect(target.querySelectorAll('[data-testid="settings-page-appearance"] p')).toHaveLength(0);

    // Workspace rows.
    expect(target.querySelector('[data-testid="workspace-layout-select"]')).not.toBeNull();
    expect(target.querySelector('[data-testid="workspace-reset-button"]')).not.toBeNull();
    expect(target.querySelector('[data-testid="workspace-export-button"]')).not.toBeNull();
    // The browser's own file control is replaced by our button with a translated label.
    const fileButton = target.querySelector('[data-testid="workspace-import-file-button"]');
    expect(fileButton?.textContent?.trim()).toBe('Choose file');
    expect(
      target.querySelector('[data-testid="workspace-import-file"]'),
    ).not.toBeNull();

    // The 3D spectrum detail stays folded by default.
    const depth = target.querySelector('[data-testid="spectrum-pref-group-depth"]');
    expect(depth).not.toBeNull();
    expect((depth as HTMLDetailsElement).open).toBe(false);
  });

  it('the file button label is translated in all three locales', () => {
    const catalogs = [enUS, ruRU, jaJP] as unknown as Record<string, string>[];
    for (const catalog of catalogs) {
      expect(
        catalog['core.settings.workspace.importFileButton'],
        'missing core.settings.workspace.importFileButton',
      ).toBeTypeOf('string');
    }
    expect(ruRU['core.settings.workspace.importFileButton' as never]).not.toBe(
      enUS['core.settings.workspace.importFileButton' as never],
    );
  });

  it('Escape and the close cross call onClose', async () => {
    open();

    target.querySelector<HTMLElement>('[data-testid="ui-dialog-close"]')!.click();
    expect(onClose).toHaveBeenCalledTimes(1);

    target.querySelector<HTMLElement>('[role="dialog"]')!.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    flushSync();
    await tick();
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it('switching sections keeps every visited page mounted, hidden and inert', async () => {
    open();

    // Only the opening page is mounted at first.
    expect(target.querySelector('[data-testid="settings-page-transmit"]')).not.toBeNull();
    expect(target.querySelector('[data-testid="settings-page-appearance"]')).toBeNull();

    menuButtons()[1].click();
    flushSync();
    await tick();

    const transmit = target.querySelector('[data-testid="settings-page-transmit"]')!;
    const appearance = target.querySelector('[data-testid="settings-page-appearance"]')!;
    // The Transmit page is still mounted (its state survives), but hidden:
    // out of the tab order and out of the accessibility tree.
    expect(transmit.hasAttribute('hidden')).toBe(true);
    expect(transmit.hasAttribute('inert')).toBe(true);
    expect(appearance.hasAttribute('hidden')).toBe(false);
    expect(appearance.hasAttribute('inert')).toBe(false);

    menuButtons()[0].click();
    flushSync();
    await tick();

    expect(target.querySelector('[data-testid="settings-page-transmit"]')).toBe(transmit);
    expect(transmit.hasAttribute('hidden')).toBe(false);
    expect(transmit.hasAttribute('inert')).toBe(false);
    expect(appearance.hasAttribute('hidden')).toBe(true);
    expect(appearance.hasAttribute('inert')).toBe(true);
  });

  it('a chosen workspace import file survives switching sections', async () => {
    open({ initialSection: 'appearance' });

    const input = target.querySelector('[data-testid="workspace-import-file"]') as HTMLInputElement;
    const file = new File(['{"theme":"gruvbox-dark"'], 'w.json', { type: 'application/json' });
    Object.defineProperty(input, 'files', { value: [file], configurable: true });
    input.dispatchEvent(new Event('change', { bubbles: true }));
    await vi.waitFor(() => {
      flushSync();
      expect(
        (target.querySelector('[data-testid="workspace-import-file-name"]') as HTMLInputElement)?.value,
      ).toBe('w.json');
    });
    await tick();

    menuButtons()[0].click();
    flushSync();
    await tick();
    menuButtons()[1].click();
    flushSync();
    await tick();

    expect(
      (target.querySelector('[data-testid="workspace-import-file-name"]') as HTMLInputElement).value,
    ).toBe('w.json');
  });

  it('a workspace reset and its Undo survive switching sections', async () => {
    open({ initialSection: 'appearance' });

    (target.querySelector('[data-testid="workspace-reset-button"]') as HTMLButtonElement).click();
    flushSync();
    await tick();
    expect(target.querySelector('[data-testid="workspace-undo-button"]')).not.toBeNull();

    menuButtons()[0].click();
    flushSync();
    await tick();
    menuButtons()[1].click();
    flushSync();
    await tick();

    expect(target.querySelector('[data-testid="workspace-undo-button"]')).not.toBeNull();
  });

  it('a pending region request keeps its guard, a refused one its error', async () => {
    let refusePost!: (ok: boolean) => void;
    const postGate = new Promise<boolean>((resolve) => { refusePost = resolve; });
    vi.stubGlobal('fetch', vi.fn(async (_url: unknown, init?: { method?: string }) => {
      if (init?.method === 'POST') {
        const ok = await postGate;
        return { ok, json: async () => ({}) } as Response;
      }
      return { ok: true, json: async () => bandPlanGoldens.config.US } as Response;
    }));
    open({ initialSection: 'appearance' });

    await vi.waitFor(() => {
      const options = [...(target.querySelector('[data-testid="spectrum-pref-region"]') as HTMLSelectElement).options];
      expect(options.map((option) => option.value)).toContain('IARU-R1');
    });
    flushSync();

    const region = target.querySelector('[data-testid="spectrum-pref-region"]') as HTMLSelectElement;
    region.value = 'IARU-R1';
    region.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    await tick();
    // One change at a time: the guarded select refuses input while it waits.
    expect(region.getAttribute('aria-disabled')).toBe('true');

    // The pending request survives a section round-trip: same node, still guarded.
    menuButtons()[0].click();
    flushSync();
    await tick();
    menuButtons()[1].click();
    flushSync();
    await tick();
    const kept = target.querySelector('[data-testid="spectrum-pref-region"]');
    expect(kept).toBe(region);
    expect((kept as HTMLSelectElement).getAttribute('aria-disabled')).toBe('true');

    // The server refuses: the error stays on the row, across sections too.
    refusePost(false);
    await vi.waitFor(() => {
      expect(target.querySelector('[data-testid="spectrum-pref-region-error"]')).not.toBeNull();
    });
    flushSync();
    menuButtons()[0].click();
    flushSync();
    await tick();
    menuButtons()[1].click();
    flushSync();
    await tick();
    expect(target.querySelector('[data-testid="spectrum-pref-region-error"]')).not.toBeNull();
  });

  it('narrow mode renders the picker before the page and activates the one-column style', () => {
    stubMatchMedia(true);
    open();

    const layout = target.querySelector('[data-testid="settings-dialog"]')!;
    expect(layout.querySelector('[data-testid="settings-menu"]')).toBeNull();
    expect(layout.firstElementChild?.querySelector('[data-testid="settings-section-button"]')).toBeTruthy();
    expect(layout.lastElementChild?.getAttribute('data-testid')).toBe('settings-page');
    expect(layout.classList.contains('is-narrow')).toBe(true);
  });

  it('the tx-audio intent lands on the Transmit page with focus there', async () => {
    open({ initialSection: 'transmit', focusSectionTitle: true });

    await tick();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(pageTitle()).toBe('Transmit');
    expect(document.activeElement?.classList.contains('st-page-title')).toBe(true);
    expect(document.activeElement?.textContent?.trim()).toBe('Transmit');
    expect(target.querySelector('#settings-tx-audio')).not.toBeNull();
  });
});

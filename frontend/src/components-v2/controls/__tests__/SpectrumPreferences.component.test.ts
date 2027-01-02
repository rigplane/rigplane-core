/**
 * MOR-5791 C2 — the spectrum and 3D preferences of Settings → Appearance and
 * tuning. Every row is bound to the store the panorama's More menu writes, so
 * a change made here is the change the More menu would make: the same value,
 * the same browser storage, visible in both places. The reset asks first and
 * leaves the Settings dialog around it open.
 *
 * The three stores are module singletons that read localStorage when the
 * module loads, so every test loads a fresh module graph — Svelte itself
 * included — over an empty storage.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import bandPlanGoldens from '../../../components/spectrum/__tests__/fixtures/band-plan-responses.json' with { type: 'json' };
import enUS from '../../../lib/i18n/locales/en-US.json' with { type: 'json' };
import ruRU from '../../../lib/i18n/locales/ru-RU.json' with { type: 'json' };
import jaJP from '../../../lib/i18n/locales/ja-JP.json' with { type: 'json' };

const testDirectory = dirname(fileURLToPath(import.meta.url));

type Stores = {
  tuning: typeof import('$lib/stores/tuning.svelte');
  stacked: typeof import('$lib/stores/stacked-trace.svelte');
  region: typeof import('$lib/stores/band-plan-region.svelte');
};

const STORAGE = {
  step: 'rigplane.tuning-step-hz',
  auto: 'rigplane.tuning-step-auto',
  stacked: 'rigplane-spectrum-stacked-trace',
  settings: 'rigplane-spectrum-stacked-trace-settings',
  collapsed: 'rigplane:panel-collapsed',
} as const;
const CONFIG_URL = '/api/v1/band-plan/config';
const GROUPS = ['step', 'scope', 'depth'];
const TUNE_KEYS = ['recede', 'rows', 'rowPeriodMs', 'floorRise', 'traceHeight', 'haze', 'rowBlend', 'rowSoften',
  'floorDrop', 'colorGain'];

let svelte: typeof import('svelte');
let target: HTMLDivElement;
/** Stands in for the Settings dialog, which closes on any Escape that reaches it. */
let host: HTMLDivElement;
let hostEscape: ReturnType<typeof vi.fn<(event: KeyboardEvent) => void>>;
let mounted: Record<string, unknown> | undefined;
let fetchMock: ReturnType<typeof vi.fn>;

const reply = (body: unknown, ok = true) => ({ ok, json: async () => body }) as Response;

/** The server's band-plan config; `acceptChange` is what it answers to a region change. */
function serveBandPlan(config: unknown = bandPlanGoldens.config.US, acceptChange = true): void {
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url !== CONFIG_URL) throw new Error(`unexpected request ${url}`);
    return init?.method === 'POST' ? reply({}, acceptChange) : reply(config);
  });
}

/** A page load with a fresh module graph; `prepare` writes the stores before the component mounts. */
async function open(prepare?: (stores: Stores) => void): Promise<Stores> {
  vi.resetModules();
  svelte = await import('svelte');
  const [tuning, stacked, region] = await Promise.all([
    import('$lib/stores/tuning.svelte'),
    import('$lib/stores/stacked-trace.svelte'),
    import('$lib/stores/band-plan-region.svelte'),
  ]);
  const stores = { tuning, stacked, region };
  (await import('$lib/i18n')).setLocale('en-US');
  prepare?.(stores);
  const { default: Preferences } = await import('../SpectrumPreferences.svelte');
  mounted = svelte.mount(Preferences, { target });
  svelte.flushSync();
  return stores;
}

function element<T extends Element>(selector: string): T {
  const found = target.querySelector<T>(selector);
  if (!found) throw new Error(`no ${selector} in the preferences`);
  return found;
}
const byId = <T extends HTMLElement>(testid: string): T => element<T>(`[data-testid="${testid}"]`);
// MOR-6325: the step and scope cards stay open; only the 3D detail card folds,
// through the same shared collapse store. `GROUPS` keeps the card order.
const group = (id: string): HTMLElement => byId<HTMLElement>(`spectrum-pref-group-${id}`);
const tune = (key: string): HTMLInputElement => element<HTMLInputElement>(`[data-setting="${key}"]`);
const regionError = (): HTMLElement | null => target.querySelector('[data-testid="spectrum-pref-region-error"]');
const confirmDialog = (): HTMLElement | null => document.querySelector<HTMLElement>('[role="alertdialog"]');
const depthOpen = (): boolean => (group('depth') as HTMLDetailsElement).open;

function change(control: HTMLSelectElement | HTMLInputElement, value: string): void {
  control.value = value;
  control.dispatchEvent(new Event('change', { bubbles: true }));
  svelte.flushSync();
}

/** The element the reset key left focused, as a click on it would. */
async function askToReset(): Promise<HTMLButtonElement> {
  const reset = byId<HTMLButtonElement>('spectrum-pref-reset');
  reset.focus();
  reset.click();
  svelte.flushSync();
  await svelte.tick();
  return reset;
}

beforeEach(() => {
  localStorage.clear();
  host = document.createElement('div');
  hostEscape = vi.fn<(event: KeyboardEvent) => void>();
  host.addEventListener('keydown', hostEscape);
  target = document.createElement('div');
  host.append(target);
  document.body.append(host);
  fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
  serveBandPlan();
});

afterEach(() => {
  if (mounted) svelte.unmount(mounted);
  mounted = undefined;
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('SpectrumPreferences (MOR-5791 C2)', () => {
  it('lists the stored preferences and none of the controls that only adjust the current reception', async () => {
    await open();
    const { stackedTraceTunables } = await import('$lib/renderers/stacked-trace-geometry');
    for (const testid of ['spectrum-pref-auto-step', 'spectrum-pref-step',
      'spectrum-pref-region', 'spectrum-pref-stacked', 'spectrum-pref-reset']) {
      expect(byId(testid), testid).toBeTruthy();
    }
    const sliders = [...target.querySelectorAll<HTMLInputElement>('[data-testid^="spectrum-pref-tune-"]')];
    expect(sliders.map((slider) => slider.dataset.setting)).toEqual(TUNE_KEYS);
    stackedTraceTunables.forEach((item, index) => {
      expect(sliders[index].min, item.key).toBe(String(item.min));
      expect(sliders[index].max, item.key).toBe(String(item.max));
      expect(sliders[index].step, item.key).toBe(String(item.step));
    });
    // Average, peak, smoothing and brightness have no stored preference: they
    // stay in the More menu and are not repeated here.
    for (const live of ['Average', 'Peak hold', 'Brightness', 'Blends neighbouring rows']) {
      expect(target.textContent, live).not.toContain(live);
    }
  });

  it('shows the tuning step and the automatic step as the More menu leaves them', async () => {
    const stores = await open((stores) => {
      stores.tuning.setTuningStep(5_000);
      stores.tuning.setAutoStep(false);
    });
    expect(stores.tuning.getTuningStep()).toBe(5_000);
    const select = byId<HTMLSelectElement>('spectrum-pref-step');
    expect(select.value).toBe('5000');
    expect(select.selectedOptions[0].textContent).toBe('5 kHz');
    expect([...select.options].map((option) => option.textContent)).toEqual([
      '10 Hz', '50 Hz', '100 Hz', '250 Hz', '500 Hz', '1 kHz', '5 kHz', '9 kHz',
      '10 kHz', '12.5 kHz', '25 kHz', '100 kHz',
    ]);
    expect(byId<HTMLInputElement>('spectrum-pref-auto-step').checked).toBe(false);
  });

  it('choosing a step here writes the shared store, keeps the automatic step on and saves both', async () => {
    const stores = await open((stores) => stores.tuning.setAutoStep(true));
    const automatic = byId<HTMLInputElement>('spectrum-pref-auto-step');
    expect(automatic.checked).toBe(true);

    change(byId<HTMLSelectElement>('spectrum-pref-step'), '500');

    expect(stores.tuning.getTuningStep()).toBe(500);
    expect(stores.tuning.isAutoStep()).toBe(true);
    expect(automatic.checked).toBe(true);
    expect(localStorage.getItem(STORAGE.step)).toBe('500');
    expect(localStorage.getItem(STORAGE.auto)).toBe('true');
  });

  it('the automatic step switch is the same store call the More menu makes', async () => {
    const stores = await open((stores) => stores.tuning.setAutoStep(false));
    const automatic = byId<HTMLInputElement>('spectrum-pref-auto-step');
    expect(automatic.checked).toBe(false);

    automatic.click();
    svelte.flushSync();

    expect(stores.tuning.isAutoStep()).toBe(true);
    expect(localStorage.getItem(STORAGE.auto)).toBe('true');
  });

  it('shows the 3D view and the ten adjustments as they are kept for this browser', async () => {
    localStorage.setItem(STORAGE.stacked, '1');
    localStorage.setItem(STORAGE.settings, JSON.stringify({ haze: 0.5 }));
    await open();

    expect(byId<HTMLInputElement>('spectrum-pref-stacked').checked).toBe(true);
    expect(tune('haze').value).toBe('0.5');
    expect(tune('haze').nextElementSibling?.textContent).toBe('0.5');
    // The default perspective is two thirds, shown rounded like the 3D tune panel shows it.
    expect(tune('recede').nextElementSibling?.textContent).toBe('0.67');
    expect(target.querySelector('[data-testid="spectrum-pref-stacked-reason"]')).toBeNull();
  });

  it('moving an adjustment writes it through the store and into the browser storage', async () => {
    const stores = await open();
    const slider = tune('recede');

    slider.value = '1.5';
    slider.dispatchEvent(new Event('input', { bubbles: true }));
    svelte.flushSync();

    expect(stores.stacked.stackedTraceSettings().recede).toBe(1.5);
    expect(slider.nextElementSibling?.textContent).toBe('1.5');
    expect(JSON.parse(localStorage.getItem(STORAGE.settings)!)).toMatchObject({ recede: 1.5 });
  });

  it('a change made in the More menu or the 3D tune panel shows here without a remount', async () => {
    const stores = await open();

    stores.stacked.setStackedTraceSettings({ rows: 64 });
    stores.stacked.setStackedTraceEnabled(true);
    svelte.flushSync();

    expect(tune('rows').value).toBe('64');
    expect(tune('rows').nextElementSibling?.textContent).toBe('64');
    expect(byId<HTMLInputElement>('spectrum-pref-stacked').checked).toBe(true);
    expect(localStorage.getItem(STORAGE.stacked)).toBe('1');
  });

  it('lists no row without a control: the waterfall colours have no stored preference, so they stay in the More menu', async () => {
    await open();

    expect(target.querySelector('[data-testid="spectrum-pref-colours"]')).toBeNull();
    // The rows left are the two step rows, the region, the 3D view and one per adjustment, each with its own control.
    const rows = [...target.querySelectorAll<HTMLElement>('.sp-row')];
    expect(rows).toHaveLength(4 + TUNE_KEYS.length);
    for (const row of rows) expect(row.querySelector('input, select'), row.textContent ?? '').not.toBeNull();
  });

  it('keeps the 3D view row guarded with its reason when the browser has no WebGL2', async () => {
    await open((stores) => stores.stacked.markStackedTraceUnavailable());

    const stacked = byId<HTMLInputElement>('spectrum-pref-stacked');
    const reason = byId('spectrum-pref-stacked-reason');
    // Guarded, never natively disabled: the control stays under the pointer
    // so its tooltip shows (the shared-element contract).
    expect(stacked.getAttribute('aria-disabled')).toBe('true');
    expect(reason.textContent).toBe('3D view is not available: this browser provides no WebGL2');
    expect(stacked.getAttribute('aria-describedby')).toBe(reason.id);
    // The adjustments are a stored preference: they stay editable for a browser that has the view.
    expect(tune('haze').disabled).toBe(false);
  });

  it('Reset 3D view asks first and changes nothing until it is confirmed', async () => {
    const stores = await open((stores) => stores.stacked.setStackedTraceSettings({ haze: 0.5 }));
    const reset = await askToReset();

    expect(confirmDialog()).not.toBeNull();
    expect(document.querySelector('[data-testid="confirm-dialog-message"]')?.textContent)
      .toBe('Restore only the ten display adjustments above.');
    expect(document.activeElement).toBe(document.querySelector('[data-testid="confirm-dialog-cancel"]'));
    expect(stores.stacked.stackedTraceSettings().haze).toBe(0.5);

    document.querySelector<HTMLButtonElement>('[data-testid="confirm-dialog-cancel"]')!.click();
    svelte.flushSync();
    await svelte.tick();

    expect(confirmDialog()).toBeNull();
    expect(stores.stacked.stackedTraceSettings().haze).toBe(0.5);
    expect(JSON.parse(localStorage.getItem(STORAGE.settings)!)).toMatchObject({ haze: 0.5 });
    // Focus returns to the key that asked.
    expect(document.activeElement).toBe(reset);
  });

  it('confirming the reset returns the ten adjustments to the defaults and keeps the 3D view choice', async () => {
    const stores = await open((stores) => {
      stores.stacked.setStackedTraceEnabled(true);
      stores.stacked.setStackedTraceSettings({ haze: 0.5, rows: 160 });
    });
    const { defaultStackedTraceSettings } = await import('$lib/renderers/stacked-trace-geometry');

    await askToReset();
    document.querySelector<HTMLButtonElement>('[data-testid="confirm-dialog-confirm"]')!.click();
    svelte.flushSync();

    expect(stores.stacked.stackedTraceSettings()).toEqual(defaultStackedTraceSettings);
    expect(tune('haze').nextElementSibling?.textContent).toBe('0.16');
    expect(tune('rows').nextElementSibling?.textContent).toBe('96');
    expect(localStorage.getItem(STORAGE.settings)).toBeNull();
    expect(confirmDialog()).toBeNull();
    expect(stores.stacked.isStackedTraceEnabled()).toBe(true);
  });

  it('Escape on the confirmation cancels only the confirmation', async () => {
    const stores = await open((stores) => stores.stacked.setStackedTraceSettings({ haze: 0.5 }));
    const reset = await askToReset();
    const escape = () => new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });

    document.querySelector<HTMLElement>('[data-testid="confirm-dialog-cancel"]')!.dispatchEvent(escape());
    svelte.flushSync();
    await svelte.tick();

    expect(hostEscape).not.toHaveBeenCalled();
    expect(confirmDialog()).toBeNull();
    expect(stores.stacked.stackedTraceSettings().haze).toBe(0.5);
    expect(document.activeElement).toBe(reset);

    // With no confirmation open the key is none of this component's business.
    reset.dispatchEvent(escape());
    expect(hostEscape).toHaveBeenCalledTimes(1);
  });

  it('Region: reads the band plan config and lists every region the server offers, named as in the More menu', async () => {
    const stores = await open();
    await vi.waitFor(() => expect(stores.region.getBandPlanRegion()).toBe('US'));
    svelte.flushSync();

    const select = byId<HTMLSelectElement>('spectrum-pref-region');
    expect([...select.options].map((option) => [option.value, option.textContent])).toEqual([
      ['US', 'US (ARRL)'],
      ['IARU-R1', 'Region 1 · Europe, Africa, Russia'],
      ['IARU-R2', 'Region 2 · The Americas'],
      ['IARU-R3', 'Region 3 · Asia-Pacific'],
    ]);
    expect(select.value).toBe('US');
    expect(select.disabled).toBe(false);
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([CONFIG_URL]);
  });

  it('Region: choosing one asks the server and follows the store once the server confirms', async () => {
    const stores = await open();
    await vi.waitFor(() => expect(stores.region.getBandPlanRegion()).toBe('US'));
    const select = byId<HTMLSelectElement>('spectrum-pref-region');

    change(select, 'IARU-R1');

    // One change at a time: the list waits for the answer.
    expect(select.getAttribute('aria-disabled')).toBe('true');
    await vi.waitFor(() => expect(stores.region.getBandPlanRegion()).toBe('IARU-R1'));
    svelte.flushSync();

    const post = fetchMock.mock.calls.find(([, init]) => init?.method === 'POST');
    expect(post).toEqual([CONFIG_URL, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ region: 'IARU-R1' }),
    }]);
    expect(select.hasAttribute('aria-disabled')).toBe(false);
    expect(select.value).toBe('IARU-R1');
    expect(regionError()).toBeNull();
  });

  it('Region: a change the server refuses keeps the confirmed region on view, says so and leaves a trace', async () => {
    serveBandPlan(bandPlanGoldens.config.US, false);
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const stores = await open();
    await vi.waitFor(() => expect(stores.region.getBandPlanRegion()).toBe('US'));
    const select = byId<HTMLSelectElement>('spectrum-pref-region');

    change(select, 'IARU-R3');
    await vi.waitFor(() => expect(regionError()).not.toBeNull());

    expect(stores.region.getBandPlanRegion()).toBe('US');
    expect(select.value).toBe('US');
    expect(select.hasAttribute('aria-disabled')).toBe(false);
    const alert = regionError()!;
    expect(alert.getAttribute('role')).toBe('alert');
    expect(alert.textContent).toBe('The band plan region did not change. Try again.');
    expect(select.getAttribute('aria-describedby')?.split(' ')).toContain(alert.id);
    // The refusal is in the console trace a support report carries.
    expect(error.mock.calls.filter((call) => String(call[0]).includes('band plan region change to IARU-R3'))).toHaveLength(1);
  });

  it('Region: a region in effect that the list does not name stays on view, as it is', async () => {
    serveBandPlan({ region: 'NEW', availableRegions: ['US'] });
    const stores = await open();
    await vi.waitFor(() => expect(stores.region.getBandPlanRegion()).toBe('NEW'));
    svelte.flushSync();

    const select = byId<HTMLSelectElement>('spectrum-pref-region');
    expect([...select.options].map((option) => [option.value, option.textContent]))
      .toEqual([['NEW', 'NEW'], ['US', 'US (ARRL)']]);
    expect(select.value).toBe('NEW');
  });

  it('Region: a list that repeats a region shows it once', async () => {
    serveBandPlan({ region: 'US', availableRegions: ['US', 'US', 'IARU-R1'] });
    const stores = await open();
    await vi.waitFor(() => expect(stores.region.getBandPlanRegion()).toBe('US'));
    svelte.flushSync();

    const select = byId<HTMLSelectElement>('spectrum-pref-region');
    expect([...select.options].map((option) => option.value)).toEqual(['US', 'IARU-R1']);
    expect(select.value).toBe('US');
  });

  it('Region: says the band plan is loading, then that it could not be loaded, and offers nothing to pick', async () => {
    let answer!: (response: Response) => void;
    fetchMock.mockImplementation(() => new Promise<Response>((resolve) => { answer = resolve; }));
    await open();

    const select = byId<HTMLSelectElement>('spectrum-pref-region');
    expect([...select.options].map((option) => option.textContent)).toEqual(['Loading band plan…']);
    expect(select.getAttribute('aria-disabled')).toBe('true');

    answer(reply({}));
    await vi.waitFor(() => expect(select.options[0].textContent).toBe('Could not load the band plan'));

    expect(select.options).toHaveLength(1);
    expect(select.getAttribute('aria-disabled')).toBe('true');
  });

  it('the 3D adjustments start folded and remember their state through the shared collapse store', async () => {
    await open();
    // The step and scope cards stay open; only the 3D card folds.
    expect(group('step').tagName).toBe('SECTION');
    expect(group('scope').tagName).toBe('SECTION');
    expect(depthOpen()).toBe(false);

    group('depth').querySelector('summary')!.click();
    svelte.flushSync();

    expect(depthOpen()).toBe(true);
    expect(JSON.parse(localStorage.getItem(STORAGE.collapsed)!)).toEqual({
      'settings-spectrum-depth': false,
    });
  });

  it('a 3D card left open on an earlier visit opens that way', async () => {
    localStorage.setItem(STORAGE.collapsed, JSON.stringify({
      'settings-spectrum-depth': false,
    }));
    await open();

    expect(depthOpen()).toBe(true);
  });

  it('every control is a tab stop with a name of its own', async () => {
    await open();

    const controls = [...target.querySelectorAll<HTMLElement>('summary, input, select, button')];
    // One folding heading, two switches, ten sliders, two lists and the reset key.
    expect(controls).toHaveLength(16);
    for (const control of controls) {
      // Nothing is pinned out of the tab order (the Settings dialog itself uses tabindex="-1").
      expect(control.getAttribute('tabindex'), control.outerHTML).not.toBe('-1');
      if (control.tagName !== 'SUMMARY') expect(control.tabIndex, control.outerHTML).toBe(0);
      const name = control.getAttribute('aria-label')
        ?? (control.id ? document.querySelector(`label[for="${control.id}"]`)?.textContent : null)
        ?? control.closest('label')?.textContent
        ?? control.textContent;
      expect(name?.trim(), control.outerHTML).not.toBe('');
    }
    // A switch is named by the label wrapped around it; a slider by its own label, without the value.
    expect(byId<HTMLInputElement>('spectrum-pref-auto-step').closest('label')?.textContent?.trim()).toBe('Step follows mode');
    expect(document.querySelector(`label[for="${tune('haze').id}"]`)?.textContent).toBe('Haze');
    expect(group('depth').querySelector('summary')?.textContent?.trim()).toBe('3D spectrum detail');
  });

  it('explains every row, slider and key with a tooltip on the control itself (MOR-6159)', async () => {
    await open();
    const catalog = enUS as unknown as Record<string, string>;
    for (const [id, key] of [
      ['spectrum-pref-auto-step', 'core.scope.more.autoStep.hint'], ['spectrum-pref-step', 'core.scope.more.step.hint'],
      ['spectrum-pref-region', 'core.scope.more.region.hint'], ['spectrum-pref-stacked', 'core.scope.more.stacked.hint'],
      ['spectrum-pref-reset', 'core.scope.preferences.depth.reset.hint'],
      ...TUNE_KEYS.map((tuneKey) => [`spectrum-pref-tune-${tuneKey}`, `core.scope.stackedTrace.tune.${tuneKey}.hint`]),
    ]) {
      expect(catalog[key], key).toBeTypeOf('string');
      expect(byId(id).title, id).toBe(catalog[key]);
    }
    expect(group('depth').querySelector('summary')?.title).toBe(catalog['core.scope.preferences.group.depth.hint']);
    expect(document.querySelectorAll('[data-testid="spectrum-preferences"] .sp-copy p')).toHaveLength(0);
  });

  it('the catalog carries every key the component reads in the three shipped locales', () => {
    const catalogs: Record<string, Record<string, string>> = {
      'en-US': enUS as unknown as Record<string, string>,
      'ru-RU': ruRU as unknown as Record<string, string>,
      'ja-JP': jaJP as unknown as Record<string, string>,
    };
    const own = [
      'core.scope.preferences.group.step', 'core.scope.preferences.group.scope', 'core.scope.preferences.group.depth',
      'core.scope.preferences.depth.reset', 'core.scope.preferences.depth.resetConfirm',
      'core.scope.preferences.group.depth.hint', 'core.scope.preferences.depth.reset.hint',
      ...TUNE_KEYS.map((key) => `core.scope.stackedTrace.tune.${key}.hint`),
      'core.scope.preferences.regionChangeFailed',
    ];
    const reused = [
      'core.scope.more.autoStep', 'core.scope.more.autoStep.hint', 'core.scope.more.step', 'core.scope.more.step.hint',
      'core.scope.more.step.hz', 'core.scope.more.step.khz',
      'core.scope.more.region', 'core.scope.more.region.hint', 'core.scope.more.region.option.US',
      'core.scope.more.region.option.IARU-R1', 'core.scope.more.region.option.IARU-R2',
      'core.scope.more.region.option.IARU-R3', 'core.scope.more.value', 'core.scope.more.bands.loading',
      'core.scope.more.bands.failed', 'core.scope.more.stacked', 'core.scope.more.stacked.hint',
      'core.scope.stackedTrace.unavailable', 'common.action.cancel',
      ...TUNE_KEYS.map((key) => `core.scope.stackedTrace.tune.${key}`),
    ];
    for (const [locale, catalog] of Object.entries(catalogs)) {
      for (const key of [...own, ...reused]) expect(catalog[key], `${locale} missing ${key}`).toBeTypeOf('string');
      // The new sentences are translated, not carried over from English.
      for (const key of own) {
        if (locale === 'en-US') continue;
        expect(catalog[key], `${locale} copies English for ${key}`).not.toBe(catalogs['en-US'][key]);
      }
    }
  });

  it('DesktopSettingsDialog mounts the preferences on the Appearance page', () => {
    const source = readFileSync(resolve(testDirectory, '../../layout/DesktopSettingsDialog.svelte'), 'utf8');

    expect(source).toContain("import SpectrumPreferences from '../controls/SpectrumPreferences.svelte';");
    const dialogAt = source.indexOf('data-testid="settings-dialog"');
    const mountAt = source.indexOf('<SpectrumPreferences />');
    expect(dialogAt).toBeGreaterThan(-1);
    expect(mountAt).toBeGreaterThan(dialogAt);
    // Mounted once: a second mount would be a second copy of the rows.
    expect(source.match(/<SpectrumPreferences\b/g)).toHaveLength(1);
  });
});

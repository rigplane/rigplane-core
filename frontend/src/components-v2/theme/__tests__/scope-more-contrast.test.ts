import { describe, it, expect } from 'vitest';
import { readFileSync, readdirSync } from 'node:fs';
import { join, resolve as resolvePath } from 'node:path';
import { getAvailableThemes } from '../theme-switcher';

// MOR-6436: words that were nearly unreadable in the light themes. Every colour
// is read from the rule that paints it, so a component that switches to an
// unreadable value fails here. In light themes text needs 4.5:1, a disabled
// control 3:1.
// Dark themes keep the exact colours they had before, so their disabled keys
// (0.45 opacity) are pinned by value and not measured.

const SRC = resolvePath(process.cwd(), 'src');
const THEME_DIR = join(SRC, 'components-v2/theme');
const strip = (css: string) => css.replace(/\/\*[\s\S]*?\*\//g, '');
const css = (path: string) => strip(readFileSync(join(SRC, path), 'utf8'));

type Tokens = Record<string, string>;
type Rgb = [number, number, number];

/** First declaration wins: tokens.css repeats names inside its media blocks. */
function tokensOf(text: string): Tokens {
  const out: Tokens = {};
  for (const [, name, value] of strip(text).matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)) out[name] ??= value.trim();
  return out;
}

/** Every declaration block that names `selector` on its own in the selector list, in source order. */
function rule(source: string, selector: string): string {
  const name = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const blocks = [...source.matchAll(new RegExp(`(?<=^|[{},])\\s*${name}\\s*(?:,[^{}]*)?\\{([^{}]*)\\}`, 'g'))];
  expect(blocks.length, `no rule for ${selector}`).toBeGreaterThan(0);
  return blocks.map((block) => block[1]).join('\n');
}

/** Body of the first rule whose whole selector text ends with `tail` (long shared selector lists). */
function ruleEndingWith(source: string, tail: string): string {
  const at = source.indexOf(`${tail} {`);
  expect(at, `no rule ending with ${tail}`).toBeGreaterThanOrEqual(0);
  return source.slice(source.indexOf('{', at) + 1, source.indexOf('}', at));
}

/** The last declaration wins, as in the cascade. */
function declared(body: string, property: string): string {
  const match = [...body.matchAll(new RegExp(`(?<=^|[;\\s])${property}:\\s*([^;]+);`, 'g'))].at(-1);
  expect(match, `no ${property} in: ${body.trim().slice(0, 120)}`).toBeDefined();
  return match![1].replace('!important', '').trim();
}

/** Present in the tokens of a light theme only. */
const LIGHT_SCHEME = '--test-light-scheme';

/** `light-dark(A, B)` paints A in a light theme and B in a dark one. */
function branch(value: string, tokens: Tokens): string {
  const inner = value.match(/^light-dark\(([\s\S]*)\)$/)?.[1];
  if (inner === undefined) return value;
  let open = 0;
  const comma = [...inner].findIndex((c) => {
    open += c === '(' ? 1 : c === ')' ? -1 : 0;
    return c === ',' && open === 0;
  });
  return (LIGHT_SCHEME in tokens ? inner.slice(0, comma) : inner.slice(comma + 1)).trim();
}

/** Follow light-dark(), var() and its fallback to a literal. */
function literal(value: string, tokens: Tokens, depth = 0): string {
  const text = branch(value.trim(), tokens);
  const ref = text.match(/^var\(\s*(--[\w-]+)\s*(?:,\s*([\s\S]+))?\)$/);
  if (!ref) return text;
  const next = tokens[ref[1]] ?? ref[2];
  expect(next && depth < 9, `cannot resolve ${value}`).toBeTruthy();
  return literal(next, tokens, depth + 1);
}

function rgba(value: string, tokens: Tokens): [...Rgb, number] {
  const text = literal(value, tokens);
  const mixed = text.match(/^color-mix\(in srgb, ([\s\S]+) (\d+)%, (transparent|[\s\S]+)\)$/);
  if (mixed) {
    const [r, g, b, a] = rgba(mixed[1], tokens);
    const share = Number(mixed[2]) / 100;
    if (mixed[3] === 'transparent') return [r, g, b, a * share];
    const rest = rgba(mixed[3], tokens);
    return [r, g, b].map((c, i) => c * share + rest[i] * (1 - share)).concat(1) as [...Rgb, number];
  }
  const hex = text.match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i)?.[1];
  if (hex) {
    const full = hex.length === 3 ? [...hex].map((c) => c + c).join('') : hex;
    return [0, 2, 4].map((i) => parseInt(full.slice(i, i + 2), 16)).concat(1) as [...Rgb, number];
  }
  const parts = text.match(/^rgba?\(([^)]*)\)$/)?.[1].split(',').map(Number);
  expect(parts, `not a colour: ${value} -> ${text}`).toBeTruthy();
  return [parts![0], parts![1], parts![2], parts![3] ?? 1];
}

const ref = (name: string) => `var(${name})`;

/** Like rule(), but returns '' when the selector has no rule (the :disabled
 * wins over the base key, so the override may not exist on old code). */
function findRule(source: string, selector: string): string {
  const name = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const blocks = [...source.matchAll(new RegExp(`(?<=^|[{},])\\s*${name}\\s*(?:,[^{}]*)?\\{([^{}]*)\\}`, 'g'))];
  return blocks.map((block) => block[1]).join('\n');
}

const over = (top: number[], under: Rgb, opacity = 1): Rgb =>
  under.map((c, i) => top[i] * (top[3] ?? 1) * opacity + c * (1 - (top[3] ?? 1) * opacity)) as Rgb;

function luminance(rgb: Rgb): number {
  const [r, g, b] = rgb.map((c) => (c / 255 <= 0.04045 ? c / 255 / 12.92 : ((c / 255 + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(a: Rgb, b: Rgb): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

const base = {
  ...tokensOf(readFileSync(join(THEME_DIR, 'tokens.css'), 'utf8')),
  ...tokensOf(css('components-v2/controls/button-tokens.css')),
};
const themes = readdirSync(join(THEME_DIR, 'themes')).filter((f) => f.endsWith('.css')).map((file) => {
  const id = file.replace(/\.css$/, '');
  const own = tokensOf(readFileSync(join(THEME_DIR, 'themes', file), 'utf8'));
  const light = getAvailableThemes().find((t) => t.id === id)?.category === 'light';
  const tokens: Tokens = { ...base, ...own, ...(light ? { [LIGHT_SCHEME]: 'light' } : {}) };
  return { id, own, tokens, light };
});
const all = [{ id: ':root', own: {} as Tokens, tokens: base as Tokens, light: false }, ...themes];
const light = all.filter((t) => t.light);
const dark = all.filter((t) => !t.light);

// ── What the components declare ─────────────────────────────────────────────
const more = css('components/spectrum/ScopeMorePanel.svelte');
const capsule = css('components/spectrum/scope-capsule.css');
const family = css('components-v2/controls/control-button.css');
const skin = css('skins/desktop-v2/semantic-controls.css');

const panelBg = declared(rule(more, '.scope-more-panel'), 'background');
const disabledTail = "[aria-checked='true'])";
const disabledKey = ruleEndingWith(family.slice(family.indexOf('.v2-control-button:disabled')), disabledTail);
const disabledHover = ruleEndingWith(family.slice(family.indexOf('.v2-control-button:disabled:hover')), `${disabledTail}:hover`);
const disabledSection = ruleEndingWith(skin, 'section :is(button, input, select):disabled');
const disabledArrow = ruleEndingWith(capsule, '.scope-step-key:disabled');
const status = css('components-v2/layout/StatusBar.svelte');
const eibi = css('components/spectrum/EiBiBrowser.svelte');
const toolbar = css('components/spectrum/SpectrumToolbar.svelte');
const settings = css('components/spectrum/ScopeSettingsPopover.svelte');
const lcd = css('components-v2/panels/lcd/LcdContrastControl.svelte');
const report = css('components-v2/dialogs/SendReportDialog.svelte');
const confirm = css('components-v2/dialogs/ConfirmDialog.svelte');
const tot = css('components-v2/controls/ManagedTotControl.svelte');
const txInput = css('components-v2/controls/TxInputDeviceControl.svelte');
const receiver = css('components-v2/vfo/ActiveReceiverToggle.svelte');
const picker = css('components-v2/controls/ThemePicker.svelte');
const keySurfaces = ['--hw-gradient-top-1', '--hw-gradient-top-2', '--hw-gradient-mid', '--hw-gradient-bottom'];

/** Text that is always read at full strength: label, foreground, background layers from the bottom up. */
const TEXT: Array<[string, string, string[]]> = [
  ['More panel reason line', declared(rule(more, '.more-reason'), 'color'), [panelBg]],
  ['More panel note', declared(rule(more, '.more-note'), 'color'), [panelBg]],
  ['More panel label', declared(rule(more, '.scope-sheet-label'), 'color'), [panelBg]],
  ['now-playing heading', declared(rule(status, '.np-detail-header'), 'color'), [declared(rule(status, '.np-detail'), 'background')]],
  ['now-playing close, hovered', declared(rule(status, '.np-close:hover'), 'color'), [declared(rule(status, '.np-detail'), 'background')]],
  ['station list close, hovered', declared(rule(eibi, '.eibi-close-btn:hover'), 'color'), [declared(rule(eibi, '.eibi-modal'), 'background')]],
  ['station list key', declared(rule(toolbar, '.eibi-browser-btn'), 'color'),
    [declared(rule(toolbar, '.layer-dropdown'), 'background'), declared(rule(toolbar, '.eibi-browser-btn'), 'background')]],
  ['scope settings label', declared(rule(settings, '.setting-label'), 'color'), [declared(rule(settings, '.scope-settings-popover'), 'background')]],
  ['scope settings close, hovered', declared(rule(settings, '.close-btn:hover'), 'color'), [declared(rule(settings, '.scope-settings-popover'), 'background')]],
  ['display settings label', declared(rule(toolbar, '.gear-label'), 'color'), [declared(rule(toolbar, '.display-gear-popover'), 'background')]],
  ...['.lcd-contrast-btn:hover', '.lcd-contrast-btn.active'].flatMap((key) => ['top', 'bottom'].map((end): [string, string, string[]] =>
    [`LCD ${key}`, declared(rule(lcd, key), 'color'), ['var(--v2-bg-app)', ref('--v2-panel-bg-gradient-' + end)]])),
];

/** Explanations and labels that only solarized-light had too pale (2.2:1); other themes are not changed here. */
const SOLARIZED: Array<[string, string, string[]]> = [
  ['report dialog help', declared(rule(report, '.help-text'), 'color'), [declared(rule(report, '.modal'), 'background')]],
  ['report dialog label', declared(rule(report, '.field-label'), 'color'), [declared(rule(report, '.modal'), 'background')]],
  ['report dialog file size', declared(rule(report, '.file-size'), 'color'), [declared(rule(report, '.file-list'), 'background')]],
  ['station list close', declared(rule(eibi, '.eibi-close-btn'), 'color'), [declared(rule(eibi, '.eibi-modal'), 'background')]],
  ['phone sheet help', declared(rule(txInput, '.tx-input-device-help'), 'color'), ['var(--v2-bg-card)']],
  ['time-out popover help', declared(rule(tot, '.managed-tot-help'), 'color'), ['var(--v2-bg-card)']],
  ['muted text', 'var(--v2-text-muted)', ['var(--v2-bg-card)']],
  ['idle key', 'var(--v2-text-subdued)', ['var(--v2-bg-card)']],
];

/** The dim "by schedule" mark on its input chip in the status bar. */
const SCHEDULE: Array<[string, string, string[]]> = [
  ['by-schedule mark', declared(rule(status, '.np-schedule'), 'color'),
    [declared(rule(status, '.np-schedule'), 'background')]],
];

/** Accent colours written as text, on every surface of the theme. */
const ACCENTS = ['cyan', 'green'].flatMap((name) => ['app', 'card', 'panel', 'darkest'].map((bg): [string, string, string[]] =>
  [`accent ${name} on ${bg}`, ref('--v2-accent-' + name), [ref('--v2-bg-' + bg)]]));

/** Words on a key filled with the accent colour. */
const ON_ACCENT: Array<[string, string]> = [
  ['confirm dialog', rule(confirm, '.btn-primary')], ['report dialog', rule(report, '.btn-primary')],
  ['receiver switch', rule(receiver, '.segment.is-active')], ['theme picker', rule(picker, '.vfo-theme-btn.active')],
  ['selected MAIN frequency digit',
    'color: var(--v2-vfo-main-freq-selected-text); background: var(--v2-vfo-main-freq-selected-bg);'],
];

/** Selected option words on the scope popovers (MOR-6436 follow-up). The
 * fixed cyan they used to read is 1.1-1.5:1 on the light popover surfaces;
 * the selection wash is part of the stack. */
const SELECTED: Array<[string, string, string[]]> = [
  ['settings selected option', declared(rule(settings, '.setting-btn.active'), 'color'),
    [declared(rule(settings, '.scope-settings-popover'), 'background'),
      declared(rule(settings, '.setting-btn.active'), 'background')]],
  ['display gear hovered key', declared(rule(toolbar, '.gear-btn:hover'), 'color'),
    [declared(rule(toolbar, '.display-gear-popover'), 'background'),
      declared(rule(toolbar, '.gear-btn:hover'), 'background')]],
  ['display gear selected key', declared(rule(toolbar, '.gear-btn.active'), 'color'),
    [declared(rule(toolbar, '.display-gear-popover'), 'background'),
      declared(rule(toolbar, '.gear-btn.active'), 'background')]],
  ['layer selected region', declared(rule(toolbar, '.region-btn.active'), 'color'),
    [declared(rule(toolbar, '.layer-dropdown'), 'background'),
      declared(rule(toolbar, '.region-btn.active'), 'background')]],
];

function weakest(pairs: Array<[string, string, string[]]>, tokens: Tokens, minimum = 4.5): string[] {
  return pairs.flatMap(([label, color, layers]) => {
    const under = opaque(layers, tokens);
    const ratio = contrast(over(rgba(color, tokens), under), under);
    return ratio < minimum ? [`${label} ${ratio.toFixed(2)}:1`] : [];
  });
}

function opaque(layers: string[], tokens: Tokens): Rgb {
  return layers.slice(1).reduce<Rgb>((under, layer) => over(rgba(layer, tokens), under),
    rgba(layers[0], tokens).slice(0, 3) as Rgb);
}

describe('MOR-6436: words stay readable in every theme', () => {
  it('measures the real themes', () => {
    expect(all.length).toBeGreaterThan(15);
    expect(light.map((t) => t.id).sort()).toEqual(
      ['catppuccin-latte', 'github-light', 'gruvbox-light', 'nord-light', 'solarized-light']);
  });

  // Dark themes may not change here; two fixed colours stay under 4.5:1 there
  // (nord: close hover 4.28, LCD key hover 3.83; one-dark: LCD key hover 4.41).
  for (const { id, tokens, light: isLight } of all) {
    const minimum = isLight ? 4.5 : 3.8;
    it(`${id}: text is at least ${minimum}:1`, () => {
      expect(weakest(TEXT, tokens, minimum)).toEqual([]);
    });
  }

  for (const { id, tokens } of light) {
    it(`${id}: words on an accent-coloured key are at least 4.5:1`, () => {
      expect(weakest(ON_ACCENT.map(([label, body]) =>
        [label, declared(body, 'color'), [declared(body, 'background')]]), tokens)).toEqual([]);
    });

    it(`${id}: disabled keys and arrows of the More panel are at least 3:1`, () => {
      const panel = opaque([panelBg], tokens);
      const weak: string[] = [];
      const measure = (label: string, color: string, opacity: string, surface: Rgb) => {
        const alpha = Number(literal(opacity, tokens));
        const ratio = contrast(over(rgba(color, tokens), panel, alpha), over(surface, panel, alpha));
        if (ratio < 3) weak.push(`${label} ${ratio.toFixed(2)}:1`);
      };
      for (const name of keySurfaces) {
        const surface = over(rgba(ref(name), tokens), panel);
        measure(`key on ${name}`, declared(disabledKey, 'color'), declared(disabledKey, 'opacity'), surface);
        measure(`hovered key on ${name}`, declared(disabledHover, 'color'), declared(disabledKey, 'opacity'), surface);
        measure(`arrow on ${name}`, declared(disabledArrow, 'color'), declared(disabledSection, 'opacity'), surface);
      }
      expect(weak).toEqual([]);
    });
  }
});

describe('MOR-6436: pale palettes', () => {
  for (const { id, tokens } of light.filter((t) => ['nord-light', 'solarized-light'].includes(t.id))) {
    it(`${id}: accent text is at least 4.5:1`, () => expect(weakest(ACCENTS, tokens)).toEqual([]));
  }
  it('solarized-light: explanations and labels are at least 4.5:1', () => {
    expect(weakest(SOLARIZED, light.find((t) => t.id === 'solarized-light')!.tokens)).toEqual([]);
  });
});

// Safari 17.4 and older drops a light-dark() declaration; the word then takes
// its container's colour, which must therefore suit the theme (MOR-6686).
describe('MOR-6686: containers give their words a readable colour', () => {
  const layout = css('components-v2/layout/RadioLayout.svelte');
  for (const { id, tokens } of light) {
    it(`${id}: station list, Now Playing card and TX controls`, () => {
      for (const [label, source, selector, surface] of [
        ['station list', eibi, '.eibi-modal', ref('--v2-bg-card')],
        ['Now Playing card', status, '.np-detail', ref('--v2-bg-card')],
        ['TX controls', layout, '.standard-tx-controls', ref('--v2-bg-panel')],
      ]) {
        const colour = rgba(declared(rule(source, selector), 'color'), tokens).slice(0, 3) as Rgb;
        const under = rgba(surface as string, tokens).slice(0, 3) as Rgb;
        expect(contrast(colour, under), label as string).toBeGreaterThanOrEqual(4.5);
      }
    });
  }
});

describe('MOR-6436: by-schedule mark', () => {
  for (const { id, tokens } of light) {
    it(`${id}: mark is at least 4.5:1 on its chip`, () => {
      expect(weakest(SCHEDULE, tokens)).toEqual([]);
    });
  }
});

describe('MOR-6436 follow-up: selected words on the scope popovers', () => {
  for (const { id, tokens } of light) {
    it(`${id}: selected words are at least 4.5:1`, () => {
      expect(weakest(SELECTED, tokens)).toEqual([]);
    });
  }
});

describe('MOR-6436 follow-up: disabled primary words in the dialogs', () => {
  for (const { id, tokens } of light) {
    it(`${id}: disabled primary words are at least 3:1`, () => {
      const weak: string[] = [];
      for (const [label, source] of [['report dialog', report], ['confirm dialog', confirm]] as Array<[string, string]>) {
        // The :disabled rule wins over the base key rule, as in the cascade
        // (it does not exist on old code, where the faded accent shows).
        const body = [findRule(source, '.btn-primary'), findRule(source, '.btn:disabled'),
          findRule(source, '.btn-primary:disabled')].join('\n');
        const modal = opaque([declared(rule(source, '.modal'), 'background')], tokens);
        const opacity = Number(literal(declared(body, 'opacity'), tokens));
        const key = over(rgba(declared(body, 'background'), tokens), modal);
        // Same faded-key model as the More panel above: the whole key (words
        // and face) is faded over the modal backdrop.
        const ratio = contrast(over(rgba(declared(body, 'color'), tokens), modal, opacity), over(key, modal, opacity));
        if (ratio < 3) weak.push(`${label} ${ratio.toFixed(2)}:1`);
      }
      expect(weak).toEqual([]);
    });
  }
});

describe('MOR-6436: dark themes keep the colours they had', () => {
  for (const { id, own, tokens } of dark) {
    it(`${id}: the changed places are painted as before`, () => {
      expect(literal(declared(rule(more, '.more-reason'), 'color'), tokens)).toBe('#c9a14a');
      const now = (source: string, selector: string) => rgba(declared(rule(source, selector), 'color'), tokens);
      expect(now(status, '.np-detail-header')).toEqual([192, 132, 252, 1]);
      expect(now(toolbar, '.eibi-browser-btn')).toEqual([192, 132, 252, 1]);
      expect(now(status, '.np-close:hover')).toEqual([255, 68, 68, 1]);
      expect(now(eibi, '.eibi-close-btn:hover')).toEqual([255, 68, 68, 1]);
      expect(now(lcd, '.lcd-contrast-btn:hover')).toEqual([200, 160, 48, 0.9]);
      expect(now(lcd, '.lcd-contrast-btn.active')).toEqual([200, 160, 48, 1]);
      expect(now(settings, '.setting-label')).toEqual([139, 148, 158, 1]);
      expect(now(settings, '.close-btn:hover')).toEqual([230, 237, 243, 1]);
      expect(now(toolbar, '.gear-label')).toEqual([139, 148, 158, 1]);
      expect(now(confirm, '.btn-primary')).toEqual([10, 10, 15, 1]);
      expect(own).not.toHaveProperty('--v2-text-schedule');
      expect(literal(declared(rule(status, '.np-schedule'), 'color'), tokens))
        .toBe(literal('var(--v2-text-dim)', tokens));
      expect(own).not.toHaveProperty('--btn-on-accent-text');
      expect(base['--v2-vfo-main-freq-selected-text']).toBe('var(--btn-on-accent-text, var(--v2-text-white))');
      expect(own).not.toHaveProperty('--btn-disabled-text');
      expect(own).not.toHaveProperty('--v2-text-selected');
      expect(literal(declared(rule(settings, '.setting-btn.active'), 'color'), tokens)).toBe('#00d4ff');
      expect(literal(declared(rule(toolbar, '.gear-btn.active'), 'color'), tokens)).toBe('#00d4ff');
      expect(literal(declared(rule(toolbar, '.region-btn.active'), 'color'), tokens)).toBe('#00d4ff');
      expect(own).not.toHaveProperty('--btn-primary-disabled-bg');
      expect(own).not.toHaveProperty('--btn-primary-disabled-opacity');
      expect(literal(declared(disabledKey, 'opacity'), tokens)).toBe('0.45');
      expect(literal(declared(disabledSection, 'opacity'), tokens)).toBe('0.45');
      expect(literal(declared(disabledKey, 'color'), tokens)).toBe(literal('var(--v2-text-dim)', tokens));
      expect(literal(declared(disabledHover, 'color'), tokens)).toBe(literal('var(--v2-text-dim)', tokens));
      expect(literal(declared(disabledArrow, 'color'), tokens)).toBe(literal('var(--v2-text-subdued)', tokens));
    });
  }
});

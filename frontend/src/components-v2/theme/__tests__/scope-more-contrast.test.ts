import { describe, it, expect } from 'vitest';
import { readFileSync, readdirSync } from 'node:fs';
import { join, resolve as resolvePath } from 'node:path';
import { getAvailableThemes } from '../theme-switcher';

// MOR-6436: words that were nearly unreadable in the light themes. Every colour
// is read from the rule that paints it, so a component that switches to an
// unreadable value fails here. Text needs 4.5:1, a disabled control 3:1.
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

/** Body of the rule whose selector list ends with `selector`. */
function rule(source: string, selector: string): string {
  const at = source.indexOf(`${selector} {`);
  expect(at, `no rule for ${selector}`).toBeGreaterThanOrEqual(0);
  return source.slice(source.indexOf('{', at) + 1, source.indexOf('}', at));
}

function declared(body: string, property: string): string {
  const match = body.match(new RegExp(`(?:^|[;\\s])${property}:\\s*([^;]+);`));
  expect(match, `no ${property} in: ${body.trim().slice(0, 120)}`).not.toBeNull();
  return match![1].replace('!important', '').trim();
}

/** Follow var() and its fallback to a literal. */
function literal(value: string, tokens: Tokens, depth = 0): string {
  const ref = value.trim().match(/^var\(\s*(--[\w-]+)\s*(?:,\s*([\s\S]+))?\)$/);
  if (!ref) return value.trim();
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
  return { id, own, tokens: { ...base, ...own }, light: getAvailableThemes().find((t) => t.id === id)?.category === 'light' };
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
const disabledKey = rule(family.slice(family.indexOf('.v2-control-button:disabled')), disabledTail);
const disabledHover = rule(family.slice(family.indexOf('.v2-control-button:disabled:hover')), `${disabledTail}:hover`);
const disabledSection = rule(skin, 'section :is(button, input, select):disabled');
const disabledArrow = rule(capsule, '.scope-step-key:disabled');
const keySurfaces = ['--hw-gradient-top-1', '--hw-gradient-top-2', '--hw-gradient-mid', '--hw-gradient-bottom'];

/** Text that is always read at full strength: label, foreground, background layers from the bottom up. */
const TEXT: Array<[string, string, string[]]> = [
  ['More panel reason line', declared(rule(more, '.more-reason'), 'color'), [panelBg]],
  ['More panel note', declared(rule(more, '.more-note'), 'color'), [panelBg]],
  ['More panel label', declared(rule(more, '.scope-sheet-label'), 'color'), [panelBg]],
];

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

  for (const { id, tokens } of all) {
    it(`${id}: text is at least 4.5:1`, () => {
      const weak = TEXT.flatMap(([label, color, layers]) => {
        const under = opaque(layers, tokens);
        const ratio = contrast(over(rgba(color, tokens), under), under);
        return ratio < 4.5 ? [`${label} ${ratio.toFixed(2)}:1`] : [];
      });
      expect(weak).toEqual([]);
    });
  }

  for (const { id, tokens } of light) {
    it(`${id}: disabled keys and arrows of the More panel are at least 3:1`, () => {
      const panel = opaque([panelBg], tokens);
      const weak: string[] = [];
      const measure = (label: string, color: string, opacity: string, surface: Rgb) => {
        const alpha = Number(literal(opacity, tokens));
        const ratio = contrast(over(rgba(color, tokens), panel, alpha), over(surface, panel, alpha));
        if (ratio < 3) weak.push(`${label} ${ratio.toFixed(2)}:1`);
      };
      for (const name of keySurfaces) {
        const surface = over(rgba(`var(${name})`, tokens), panel);
        measure(`key on ${name}`, declared(disabledKey, 'color'), declared(disabledKey, 'opacity'), surface);
        measure(`hovered key on ${name}`, declared(disabledHover, 'color'), declared(disabledKey, 'opacity'), surface);
        measure(`arrow on ${name}`, declared(disabledArrow, 'color'), declared(disabledSection, 'opacity'), surface);
      }
      expect(weak).toEqual([]);
    });
  }
});

describe('MOR-6436: dark themes keep the colours they had', () => {
  for (const { id, own, tokens } of dark) {
    it(`${id}: amber and disabled keys are unchanged`, () => {
      expect(literal(declared(rule(more, '.more-reason'), 'color'), tokens)).toBe('#c9a14a');
      expect(own).not.toHaveProperty('--btn-disabled-text');
      expect(literal(declared(disabledKey, 'opacity'), tokens)).toBe('0.45');
      expect(literal(declared(disabledSection, 'opacity'), tokens)).toBe('0.45');
      expect(literal(declared(disabledKey, 'color'), tokens)).toBe(literal('var(--v2-text-dim)', tokens));
      expect(literal(declared(disabledHover, 'color'), tokens)).toBe(literal('var(--v2-text-dim)', tokens));
      expect(literal(declared(disabledArrow, 'color'), tokens)).toBe(literal('var(--v2-text-subdued)', tokens));
    });
  }
});

/**
 * MOR-6208: window-tokens.css is the single source of colours and sizes
 * for the shared window elements. Pins the spec table (sections 2-3):
 * every --ui-* colour resolves for dark (:root) and for each of the five
 * light themes, the special lcd-blue/lcd-warm themes take the dark values
 * (no override block), and no literal colour lives inside the components.
 */
import { describe, it, expect } from 'vitest';
import { readFileSync, readdirSync } from 'node:fs';
import { dirname, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const tokensPath = resolvePath(here, '..', '..', '..', '..', 'public', 'window-tokens.css');
const uiDir = resolvePath(here, '..');

const LIGHT_THEMES = [
  'solarized-light',
  'catppuccin-latte',
  'nord-light',
  'gruvbox-light',
  'github-light',
];

// Spec section 3, colour rows. Sizes live in :root (+ the touch media
// query) and are inherited by every theme, so they are not repeated here.
const COLOR_TOKENS: Record<string, { dark: string; light: string }> = {
  '--ui-surface': { dark: '#222833', light: '#fbfcfd' },
  '--ui-surface-soft': { dark: '#262c38', light: '#f3f6f8' },
  '--ui-field': { dark: '#1d222b', light: '#fff' },
  '--ui-button': { dark: '#363f4f', light: '#fff' },
  '--ui-hover': { dark: '#2e3644', light: '#eaf1f2' },
  '--ui-line': { dark: '#3b4454', light: '#d7dee5' },
  '--ui-line-thin': { dark: '#313948', light: '#e4e9ee' },
  '--ui-edge': { dark: '#667285', light: '#7d8996' },
  '--ui-text': { dark: '#eef3f6', light: '#151b22' },
  '--ui-text-soft': { dark: '#b6c1ca', light: '#53606c' },
  '--ui-accent': { dark: '#88c0d0', light: '#0f6f62' },
  '--ui-solid': { dark: '#88c0d0', light: '#0f7a6c' },
  '--ui-on-solid': { dark: '#10212a', light: '#fff' },
  '--ui-selected': { dark: '#2f4650', light: '#dff4f0' },
  '--ui-danger': { dark: '#ffaaa1', light: '#a12018' },
  '--ui-shadow': { dark: '0 12px 34px #0003', light: '0 10px 32px #17171712' },
  '--ui-backdrop': { dark: '#0005', light: '#0005' },
};

// Spec section 3, size rows (desktop values; touch overrides below).
const SIZE_TOKENS: Record<string, string> = {
  '--ui-control-height': '36px',
  '--ui-field-height': '36px',
  '--ui-icon-button': '36px',
  '--ui-radius': '7px',
  '--ui-radius-window': '13px',
  '--ui-gap': '10px',
  '--ui-gap-section': '14px',
  '--ui-pad': '20px',
};

function readTokens(): string {
  return readFileSync(tokensPath, 'utf8');
}

/** Custom properties of the first `:root { ... }` block (dark). */
function rootBlock(css: string): string {
  const match = css.match(/:root\s*\{([^}]*)\}/);
  expect(match, 'window-tokens.css must define a :root (dark) block').not.toBeNull();
  return match![1];
}

/**
 * Custom properties of the rule whose selector list names the
 * `:root[data-theme="<id>"]` theme (one grouped block today), or null.
 */
function themeBlock(css: string, id: string): string | null {
  for (const m of css.matchAll(/([^{}]+)\{([^}]*)\}/g)) {
    if (m[1].includes(`[data-theme="${id}"]`) && definedNames(m[2]).size > 0) return m[2];
  }
  return null;
}

function definedNames(block: string): Set<string> {
  const names = new Set<string>();
  for (const m of block.matchAll(/(--ui-[a-z-]+)\s*:/g)) names.add(m[1]);
  return names;
}

function valueOf(block: string, name: string): string | null {
  const match = block.match(new RegExp(`${name}\\s*:\\s*([^;]+);`));
  return match ? match[1].trim() : null;
}

describe('window-tokens.css', () => {
  it(':root defines every colour and size token', () => {
    const names = definedNames(rootBlock(readTokens()));
    for (const name of [...Object.keys(COLOR_TOKENS), ...Object.keys(SIZE_TOKENS)]) {
      expect(names.has(name), `${name} missing in :root`).toBe(true);
    }
  });

  it('pins the dark colour values from the spec table', () => {
    const root = rootBlock(readTokens());
    for (const [name, { dark }] of Object.entries(COLOR_TOKENS)) {
      expect(valueOf(root, name), `${name} dark`).toBe(dark);
    }
  });

  it('pins the desktop size values from the spec table', () => {
    const root = rootBlock(readTokens());
    for (const [name, value] of Object.entries(SIZE_TOKENS)) {
      expect(valueOf(root, name), `${name} desktop`).toBe(value);
    }
  });

  it.each(LIGHT_THEMES)('light theme %s defines every colour token', (id) => {
    const block = themeBlock(readTokens(), id);
    expect(block, `missing :root[data-theme="${id}"] block`).not.toBeNull();
    for (const name of Object.keys(COLOR_TOKENS)) {
      expect(definedNames(block!).has(name), `${name} missing for ${id}`).toBe(true);
    }
  });

  it.each(LIGHT_THEMES)('light theme %s pins the spec light values', (id) => {
    const block = themeBlock(readTokens(), id)!;
    for (const [name, { light }] of Object.entries(COLOR_TOKENS)) {
      expect(valueOf(block, name), `${name} on ${id}`).toBe(light);
    }
  });

  it('leaves the special lcd-blue and lcd-warm themes on the dark values', () => {
    const css = readTokens();
    expect(themeBlock(css, 'lcd-blue')).toBeNull();
    expect(themeBlock(css, 'lcd-warm')).toBeNull();
  });

  it('overrides touch sizes without touching colours', () => {
    const css = readTokens();
    expect(css).toMatch(/@media[^{]*pointer:\s*coarse/);
    expect(css).toMatch(/--ui-control-height:\s*44px/);
    expect(css).toMatch(/--ui-field-height:\s*44px/);
    expect(css).toMatch(/--ui-pad:\s*12px/);
    expect(css).toMatch(/--ui-radius-window:\s*12px/);
  });

  it('uses no literal colour inside the ui components', () => {
    const hex = /#[0-9a-fA-F]{3,8}\b/;
    for (const file of readdirSync(uiDir)) {
      if (!file.endsWith('.svelte')) continue;
      const source = readFileSync(resolvePath(uiDir, file), 'utf8');
      expect(source, `${file} must not contain a literal colour`).not.toMatch(hex);
    }
  });

  it('resolves every component var() through --ui-* (plus the app chrome offset)', () => {
    const ALLOWED = new Set(['--ui-', '--rp-chrome-top']);
    for (const file of readdirSync(uiDir)) {
      if (!file.endsWith('.svelte')) continue;
      const source = readFileSync(resolvePath(uiDir, file), 'utf8');
      for (const m of source.matchAll(/var\(\s*(--[a-zA-Z0-9-]+)/g)) {
        const ok = [...ALLOWED].some((prefix) => m[1].startsWith(prefix));
        expect(ok, `${file} references ${m[1]}`).toBe(true);
      }
    }
  });
});

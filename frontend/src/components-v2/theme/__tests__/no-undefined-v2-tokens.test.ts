import { describe, it, expect } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import { join, resolve, relative } from 'node:path';

// MOR-6393: in a light theme the phone TX settings sheet, other bottom sheets
// and dialogs, and the collapsed panel buttons kept a dark background while
// their text followed the light theme. Cause: components read CSS variables
// that NO theme defines (`--v2-bg-primary`, `--v2-bg-elevated`, ...), so the
// hard-coded dark fallback always won. This test pins two invariants:
//
//   (a) every `var(--v2-NAME)` read under src/ resolves to a name that is
//       defined in ../tokens.css or set at run time by the code;
//   (b) every light theme (category 'light' in ../theme-switcher.ts) defines
//       every `--v2-bg-*` / `--v2-text-*` name the UI reads — otherwise the
//       name falls through to the dark tokens.css default.
//
// Template-built names (e.g. `--v2-vfo-${receiver}-freq-active`) are resolved
// against their real value domains, never blanket-skipped.

const SRC = resolve(process.cwd(), 'src');
const SELF = resolve(process.cwd(), 'src/components-v2/theme/__tests__/no-undefined-v2-tokens.test.ts');
const TOKENS_CSS = resolve(process.cwd(), 'src/components-v2/theme/tokens.css');
const THEMES_DIR = resolve(process.cwd(), 'src/components-v2/theme/themes');
const SCANNED_EXTENSIONS = new Set(['.svelte', '.ts', '.css']);

function* walk(dir: string): Generator<string> {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) {
      yield* walk(path);
    } else if (SCANNED_EXTENSIONS.has(entry.name.slice(entry.name.lastIndexOf('.')))) {
      yield path;
    }
  }
}

/** Remove comments so a token name mentioned in prose is not a "read". */
function stripComments(source: string): string {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^[ \t]*\/\/.*$/gm, '');
}

/** Custom properties a file DECLARES (`--v2-x: ...`), as opposed to reads. */
function declaredNames(source: string): string[] {
  return [...source.matchAll(/(?<![\w-])(--v2-[\w-]+)\s*:/g)].map((m) => m[1]);
}

/** Reads `var(--v2-NAME)`, including template-built names (`${...}` kept). */
function readNames(source: string): string[] {
  return [
    ...source.matchAll(
      /var\(\s*(--v2-[A-Za-z0-9_-]*(?:\$\{[^}]*\}[A-Za-z0-9_-]*)*)\s*[,)]/g,
    ),
  ].map((m) => m[1]);
}

// ── Definition set ──────────────────────────────────────────────────────────
// tokens.css is the single base definition layer; themes only OVERRIDE it, so
// a name a theme file declares but tokens.css does not is still undefined for
// every other theme. On top of that, code may set a custom property at run
// time: `style.setProperty('--v2-x', ...)`, a Svelte `style:--v2-x=...`
// directive, or a scoped declaration inside a component <style> block.
const defined = new Set(declaredNames(readFileSync(TOKENS_CSS, 'utf8')));

// Known limit: a name counts as defined when ANY component declares it, so a
// name declared in one component but only read in another still passes.

const files = [...walk(SRC)].filter((f) => f !== SELF);
const sources = new Map(files.map((f) => [f, readFileSync(f, 'utf8')]));

for (const [file, source] of sources) {
  if (file.startsWith(THEMES_DIR)) continue; // per-theme overrides are not base definitions
  for (const match of source.matchAll(/setProperty\(\s*['"`](--v2-[\w-]+)['"`]/g)) {
    defined.add(match[1]);
  }
  for (const match of source.matchAll(/style:--v2-[\w-]+=/g)) {
    defined.add(match[0].slice('style:'.length, -1));
  }
  if (file.endsWith('.svelte') || file.endsWith('.ts')) {
    for (const name of declaredNames(stripComments(source))) {
      defined.add(name);
    }
  }
}

// ── Template domains ────────────────────────────────────────────────────────
// Every `${...}` placeholder is resolved against the values the code can
// actually substitute, and EACH resolved name must be defined.
const RECEIVER_IDS = ['main', 'sub']; // ReceiverId in the VFO components

/** Values of every `--v2-badge-*-color` token (base + per-theme overrides):
 *  those names land in `var(--v2-badge-${color}-text)` (VfoPanel). */
function badgeColorNames(): string[] {
  const values = new Set<string>();
  const themeFiles = [TOKENS_CSS, ...readdirSync(THEMES_DIR)
    .filter((f) => f.endsWith('.css'))
    .map((f) => join(THEMES_DIR, f))];
  for (const file of themeFiles) {
    for (const match of readFileSync(file, 'utf8')
      .matchAll(/--v2-badge-[\w-]+-color:\s*([a-z]+)\b/g)) {
      values.add(match[1]);
    }
  }
  return [...values];
}

function resolveTemplate(name: string): string[] {
  const parts = name.split(/\$\{[^}]*\}/);
  const placeholderCount = parts.length - 1;
  if (placeholderCount === 0) return [name];
  let domain: string[];
  if (name.startsWith('--v2-badge-')) {
    domain = badgeColorNames();
  } else if (name.startsWith('--v2-receiver-') || name.startsWith('--v2-vfo-')) {
    domain = RECEIVER_IDS;
  } else {
    throw new Error(
      `no value domain known for template token "${name}" — ` +
        'extend resolveTemplate() instead of skipping the prefix',
    );
  }
  if (placeholderCount > 1) {
    throw new Error(`template token "${name}" has more than one placeholder`);
  }
  return domain.map((value) => parts[0] + value + parts[1]);
}

// ── Part (a): no read of an undefined --v2-* name ───────────────────────────
describe('MOR-6393: no undefined --v2-* custom property reads', () => {
  it('every var(--v2-NAME) read resolves to a defined name', () => {
    const failures: string[] = [];
    for (const [file, source] of sources) {
      const readSource = file.endsWith('.css')
        ? stripComments(source)
        : stripComments(source);
      for (const raw of readNames(readSource)) {
        let resolved: string[];
        try {
          resolved = resolveTemplate(raw);
        } catch (err) {
          failures.push(`${relative(SRC, file)}: ${(err as Error).message}`);
          continue;
        }
        for (const name of resolved) {
          if (!defined.has(name)) {
            failures.push(
              `${relative(SRC, file)} reads var(${raw})` +
                (raw === name ? '' : ` → ${name}`) +
                ' — not defined in tokens.css and not set by code',
            );
          }
        }
      }
    }
    expect(failures).toEqual([]);
  });
});

// ── Part (b): light themes must define every --v2-bg-* / --v2-text-* read ──
describe('MOR-6393: light themes define every --v2-bg-* / --v2-text-* the UI reads', () => {
  const switcherSource = readFileSync(
    resolve(process.cwd(), 'src/components-v2/theme/theme-switcher.ts'),
    'utf8',
  );
  const lightThemeIds = [
    ...switcherSource.matchAll(
      /\{\s*id:\s*'([\w-]+)',[^}]*?category:\s*'light'/g,
    ),
  ].map((m) => m[1]);

  const usedSurfaceNames = new Set<string>();
  for (const source of sources.values()) {
    for (const raw of readNames(stripComments(source))) {
      for (const name of resolveTemplate(raw)) {
        if (/^--v2-(bg|text)-/.test(name)) usedSurfaceNames.add(name);
      }
    }
  }

  it('found light themes in theme-switcher.ts', () => {
    expect(lightThemeIds.length).toBeGreaterThan(0);
  });

  for (const id of lightThemeIds) {
    it(`${id} defines every used --v2-bg-* / --v2-text-* name`, () => {
      const themeSource = readFileSync(join(THEMES_DIR, `${id}.css`), 'utf8');
      const themeDefined = new Set(declaredNames(themeSource));
      const missing = [...usedSurfaceNames].filter((n) => !themeDefined.has(n));
      expect(missing).toEqual([]);
    });
  }
});

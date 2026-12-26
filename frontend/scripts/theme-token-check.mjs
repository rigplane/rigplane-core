#!/usr/bin/env node
/**
 * Theme token lint (MOR-6393).
 *
 * Static style checks that read product source text, so they live here
 * instead of the vitest suite (see src/__tests__/source-text-pins.meta.test.ts).
 *
 * Why these checks exist: in a light theme the phone TX settings sheet,
 * other bottom sheets and dialogs, and the collapsed panel buttons kept a
 * dark background while their text followed the light theme. Cause:
 * components read CSS variables that NO theme defines, so the hard-coded
 * dark fallback always won. And the station list turned light in light
 * themes, leaving its cyan text unreadable (1.5:1 in nord-light).
 *
 * What it checks
 * --------------
 * 1. Every `var(--v2-NAME)` read under src/ resolves to a name defined in
 *    tokens.css or set at run time by code. Template-built names (e.g.
 *    `--v2-vfo-${receiver}-freq-active`) resolve against their real value
 *    domains, never blanket-skipped.
 * 2. Every light theme (category 'light' in theme-switcher.ts) defines
 *    every `--v2-bg-*` / `--v2-text-*` name the UI reads; otherwise the
 *    name falls through to the dark tokens.css default.
 * 3. The station list text in EiBiBrowser.svelte reaches at least 4.5:1 in
 *    every theme on its real background, using the colour and background
 *    declarations read from the component style blocks. Translucent tints
 *    are composited over the opaque surface. Rows dimmed with opacity for
 *    off-air stations are out of scope: dimming is deliberate de-emphasis.
 *    The five cyan rules resolve per theme (light-dark() light branch in
 *    light themes, dark branch elsewhere), and every non-light theme must
 *    show #00d4ff on them, the pre-MOR-6393 dark colour.
 * 4. State-coloured words that read badly on light surfaces take a readable
 *    theme colour in light themes through light-dark() (StatusBar reason /
 *    bad-link / codec-fallback words on the light status bar, the Now
 *    Playing station name on its card, and the power-off overlay words and
 *    icon on its always-dark backdrop). Each covered rule must declare its
 *    colour as light-dark(), and the light branch must reach at least 4.5:1
 *    on the real background in every light theme. Dots and icons keep the
 *    state colour, so dark themes are untouched by construction.
 *
 * Design constraints
 * ------------------
 * - Plain Node ESM. No npm dependencies.
 * - Paths resolve from this script's location, not the current directory.
 *
 * Exit code
 * ---------
 *   0  checks pass
 *   1  one or more findings (one line per finding)
 *   2  internal script error
 */

import { readdirSync, readFileSync } from 'node:fs';
import { dirname, join, relative, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

// frontend/scripts/theme-token-check.mjs -> frontend/src/...
const SRC = resolvePath(__dirname, '..', 'src');
const THEME_DIR = join(SRC, 'components-v2', 'theme');
const TOKENS_CSS = join(THEME_DIR, 'tokens.css');
const THEMES_DIR = join(THEME_DIR, 'themes');
const SWITCHER_PATH = join(THEME_DIR, 'theme-switcher.ts');
const EIBI_PATH = join(SRC, 'components', 'spectrum', 'EiBiBrowser.svelte');
const STATUSBAR_PATH = join(SRC, 'components-v2', 'layout', 'StatusBar.svelte');
const APP_HOST_PATH = join(SRC, 'AppGlobalHost.svelte');

const failures = [];

function fail(message) {
  failures.push(message);
}

function rel(path) {
  return relative(SRC, path);
}

// ── Shared source helpers ──────────────────────────────────────────────────

const SCANNED_EXTENSIONS = new Set(['.svelte', '.ts', '.css']);

function* walk(dir) {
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
function stripComments(source) {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^[ \t]*\/\/.*$/gm, '');
}

/** Custom properties a file DECLARES (`--v2-x: ...`), as opposed to reads. */
function declaredNames(source) {
  return [...source.matchAll(/(?<![\w-])(--v2-[\w-]+)\s*:/g)].map((m) => m[1]);
}

/** Reads `var(--v2-NAME)`, including template-built names (`${...}` kept). */
function readNames(source) {
  return [
    ...source.matchAll(
      /var\(\s*(--v2-[A-Za-z0-9_-]*(?:\$\{[^}]*\}[A-Za-z0-9_-]*)*)\s*[,)]/g,
    ),
  ].map((m) => m[1]);
}

// ── Check 1+2 definition set ──────────────────────────────────────────────
// tokens.css is the single base definition layer; themes only OVERRIDE it, so
// a name a theme file declares but tokens.css does not is still undefined for
// every other theme. On top of that, code may set a custom property at run
// time: `style.setProperty('--v2-x', ...)`, a Svelte `style:--v2-x=...`
// directive, or a scoped declaration inside a component <style> block.
function buildDefinitionSet(sources) {
  const defined = new Set(declaredNames(stripComments(readFileSync(TOKENS_CSS, 'utf8'))));

  // Known limit: a name counts as defined when ANY component declares it, so a
  // name declared in one component but only read in another still passes.
  for (const [file, source] of sources) {
    if (file.startsWith(THEMES_DIR)) continue; // per-theme overrides are not base definitions
    const code = stripComments(source);
    for (const match of code.matchAll(/setProperty\(\s*['"`](--v2-[\w-]+)['"`]/g)) {
      defined.add(match[1]);
    }
    for (const match of code.matchAll(/style:--v2-[\w-]+=/g)) {
      defined.add(match[0].slice('style:'.length, -1));
    }
    if (file.endsWith('.svelte') || file.endsWith('.ts')) {
      for (const name of declaredNames(code)) {
        defined.add(name);
      }
    }
  }
  return defined;
}

// ── Template domains ──────────────────────────────────────────────────────
// Every `${...}` placeholder is resolved against the values the code can
// actually substitute, and EACH resolved name must be defined.
const RECEIVER_IDS = ['main', 'sub']; // ReceiverId in the VFO components

/** Values of every `--v2-badge-*-color` token (base + per-theme overrides):
 *  those names land in `var(--v2-badge-${color}-text)` (VfoPanel). */
function badgeColorNames() {
  const values = new Set();
  const themeFiles = [TOKENS_CSS, ...readdirSync(THEMES_DIR)
    .filter((f) => f.endsWith('.css'))
    .map((f) => join(THEMES_DIR, f))];
  for (const file of themeFiles) {
    for (const match of stripComments(readFileSync(file, 'utf8'))
      .matchAll(/--v2-badge-[\w-]+-color:\s*([a-z]+)\b/g)) {
      values.add(match[1]);
    }
  }
  return [...values];
}

function resolveTemplate(name) {
  const parts = name.split(/\$\{[^}]*\}/);
  const placeholderCount = parts.length - 1;
  if (placeholderCount === 0) return [name];
  let domain;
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

// ── Check 1: no read of an undefined --v2-* name ───────────────────────────
function checkNoUndefinedReads(sources, defined) {
  for (const [file, source] of sources) {
    for (const raw of readNames(stripComments(source))) {
      let resolved;
      try {
        resolved = resolveTemplate(raw);
      } catch (err) {
        fail(`${rel(file)}: ${err.message}`);
        continue;
      }
      for (const name of resolved) {
        if (!defined.has(name)) {
          fail(
            `${rel(file)} reads var(${raw})` +
              (raw === name ? '' : ` → ${name}`) +
              ' — not defined in tokens.css and not set by code',
          );
        }
      }
    }
  }
}

// Light-theme ids from the switcher catalogue (shared by checks 2 and 4).
function lightThemeIds() {
  const switcherSource = readFileSync(SWITCHER_PATH, 'utf8');
  return [
    ...switcherSource.matchAll(
      /\{\s*id:\s*'([\w-]+)',[^}]*?category:\s*'light'/g,
    ),
  ].map((m) => m[1]);
}

// ── Check 2: light themes define every used --v2-bg-* / --v2-text-* ────────
function checkLightThemes(sources) {
  const ids = lightThemeIds();

  if (ids.length === 0) {
    fail('no light themes found in theme-switcher.ts');
    return;
  }

  const usedSurfaceNames = new Set();
  for (const source of sources.values()) {
    for (const raw of readNames(stripComments(source))) {
      let resolved;
      try {
        resolved = resolveTemplate(raw);
      } catch {
        continue; // already reported by check 1
      }
      for (const name of resolved) {
        if (/^--v2-(bg|text)-/.test(name)) usedSurfaceNames.add(name);
      }
    }
  }

  for (const id of ids) {
    let themeSource;
    try {
      themeSource = readFileSync(join(THEMES_DIR, `${id}.css`), 'utf8');
    } catch {
      fail(`light theme '${id}' has no ${id}.css in themes/`);
      continue;
    }
    const themeDefined = new Set(declaredNames(stripComments(themeSource)));
    const missing = [...usedSurfaceNames].filter((n) => !themeDefined.has(n));
    if (missing.length > 0) {
      fail(`light theme '${id}' does not define: ${missing.sort().join(', ')}`);
    }
  }
}

// ── Check 3: station list contrast ─────────────────────────────────────────

function styleOf(path) {
  const source = readFileSync(path, 'utf8');
  return [...source.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)]
    .map((m) => stripComments(m[1]))
    .join('\n');
}

function ruleBody(style, pattern, what) {
  const m = style.match(pattern);
  if (!m) {
    fail(`${rel(EIBI_PATH)}: missing rule matching ${pattern} (${what})`);
    return null;
  }
  return m[1];
}

function colorDecl(body, what) {
  if (body === null) return null;
  const m = body.match(/(?:^|[;\s{])color:\s*([^;]+);/);
  if (!m) {
    fail(`${rel(EIBI_PATH)}: no color declaration in ${what}`);
    return null;
  }
  return m[1].trim().replace(/\s*!important\s*$/, '').trim();
}

/** Split a station-list colour into light/dark branches (a plain colour covers both). */
function stationBranches(decl) {
  if (decl === null) return null; // missing declaration already reported
  const args = lightDarkArgs(decl);
  if (args) return { light: args[0], dark: args[1] };
  return { light: decl, dark: decl };
}

/** Resolve a branch (hex literal or var()) to sRGB plus its hex text. */
function stationBranchPaint(expr, tokens, base, where) {
  const vm = expr.match(/^var\(\s*(--[\w-]+)\s*(?:,\s*([\s\S]+?))?\)$/);
  const value = vm ? (resolve(vm[1], tokens, base) ?? vm[2]?.trim() ?? null) : expr;
  if (!value) {
    fail(`${where}: no resolvable colour in: ${expr}`);
    return null;
  }
  if (!/^#[0-9a-fA-F]{3,6}$/.test(value)) {
    fail(`${where}: not a hex literal: ${value}`);
    return null;
  }
  return { rgb: rgbOf(value), hex: value.toLowerCase() };
}

function rgbaOf(body, what) {
  if (body === null) return null;
  const m = body.match(/background:\s*rgba?\(([^)]*)\)/);
  if (!m) {
    fail(`${rel(EIBI_PATH)}: no rgba() background in ${what}`);
    return null;
  }
  const nums = m[1].split(',').map((s) => parseFloat(s.trim()));
  return [nums[0], nums[1], nums[2], nums[3] ?? 1];
}

function bgVar(body, what) {
  if (body === null) return null;
  const m = body.match(/background:\s*(var\(--[\w-]+(?:\s*,[^)]*)?\)[^;]*)/);
  if (!m) {
    fail(`${rel(EIBI_PATH)}: no var() background in ${what}`);
    return null;
  }
  return m[1];
}

function parseTokens(text) {
  const out = {};
  const re = /(--[\w-]+):\s*([^;]+);/g;
  let m;
  const code = stripComments(text);
  while ((m = re.exec(code))) out[m[1]] = m[2].trim();
  return out;
}

/** Resolve a custom property through `var()` indirection, theme over base. */
function resolve(name, theme, base, depth = 0) {
  if (depth > 8) return null;
  const value = theme[name] ?? base[name];
  if (!value) return null;
  const ref = value.match(/^var\(\s*(--[\w-]+)\s*(?:,\s*([\s\S]+))?\)$/);
  if (!ref) return value;
  return resolve(ref[1], theme, base, depth + 1) ?? ref[2]?.trim() ?? null;
}

function rgbOf(hex) {
  let h = hex.trim().replace('#', '');
  if (h.length === 3)
    h = h
      .split('')
      .map((c) => c + c)
      .join('');
  return [
    parseInt(h.slice(0, 2), 16),
    parseInt(h.slice(2, 4), 16),
    parseInt(h.slice(4, 6), 16),
  ];
}

/** Alpha-composite an rgba tint over an opaque sRGB background. */
function composite(bg, tint) {
  const a = tint[3];
  return [
    tint[0] * a + bg[0] * (1 - a),
    tint[1] * a + bg[1] * (1 - a),
    tint[2] * a + bg[2] * (1 - a),
  ];
}

function luminanceRgb([r, g, b]) {
  const chan = (v) => {
    const s = v / 255;
    return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b);
}

function contrastRgb(fg, bg) {
  const hi = luminanceRgb(fg);
  const lo = luminanceRgb(bg);
  const [a, b] = hi > lo ? [hi, lo] : [lo, hi];
  return (a + 0.05) / (b + 0.05);
}

/** Split a captured `var(--name[, fallback])` into its token name and fallback. */
function varRef(expr) {
  if (expr === null) return null; // missing declaration already reported
  const m = expr.match(/var\(\s*(--[\w-]+)\s*(?:,\s*([^)]*))?\)/);
  if (!m) {
    fail(`${rel(EIBI_PATH)}: expected a var() reference in: ${expr}`);
    return null;
  }
  return { name: m[1], fallback: m[2]?.trim() ?? null };
}

const MIN_RATIO = 4.5;

function checkStationListContrast() {
  const eibiStyle = styleOf(EIBI_PATH);

  // Colours and backgrounds the component actually declares: a component
  // that switches to an unreadable variable must fail here. The five cyan
  // rules are light-dark(): light branch in light themes, #00d4ff elsewhere.
  const colFreqBranches = stationBranches(colorDecl(ruleBody(eibiStyle, /\.col-freq\s*\{([^}]*)\}/, 'frequency column'), 'frequency column'));
  const sortableHoverBranches = stationBranches(colorDecl(ruleBody(eibiStyle, /\.eibi-table\s+th\.sortable:hover\s*\{([^}]*)\}/, 'sortable header hover'), 'sortable header hover'));
  const pageBtnHoverBranches = stationBranches(colorDecl(ruleBody(eibiStyle, /\.page-btn:hover:not\(:disabled\)\s*\{([^}]*)\}/, 'page button hover'), 'page button hover'));
  const fetchBtnBranches = stationBranches(colorDecl(ruleBody(eibiStyle, /\.eibi-fetch-btn\s*\{([^}]*)\}/, 'fetch button'), 'fetch button'));
  const tuneBtnBranches = stationBranches(colorDecl(ruleBody(eibiStyle, /\.tune-btn\s*\{([^}]*)\}/, 'tune button'), 'tune button'));

  const modalRef = varRef(bgVar(ruleBody(eibiStyle, /\.eibi-modal\s*\{([^}]*)\}/, 'modal surface'), 'modal surface'));
  const theadRef = varRef(bgVar(ruleBody(eibiStyle, /\.eibi-table\s+thead\s*\{([^}]*)\}/, 'table header'), 'table header'));
  const expandedBg = rgbaOf(ruleBody(eibiStyle, /\.station-row\.expanded\s*\{([^}]*)\}/, 'expanded row'), 'expanded row');
  const detailRowBg = rgbaOf(ruleBody(eibiStyle, /\.detail-row\s+td\s*\{([^}]*)\}/, 'detail row'), 'detail row');
  const fetchBtnBg = rgbaOf(ruleBody(eibiStyle, /\.eibi-fetch-btn\s*\{([^}]*)\}/, 'fetch button'), 'fetch button');
  const tuneBtnBg = rgbaOf(ruleBody(eibiStyle, /\.tune-btn\s*\{([^}]*)\}/, 'tune button'), 'tune button');

  const decls = [colFreqBranches, sortableHoverBranches, pageBtnHoverBranches, fetchBtnBranches, tuneBtnBranches];
  const refs = [modalRef, theadRef];
  const tints = [expandedBg, detailRowBg, fetchBtnBg, tuneBtnBg];
  if (decls.some((d) => d === null) || refs.some((r) => r === null) || tints.some((t) => t === null)) return; // missing declaration already reported

  const base = parseTokens(readFileSync(join(THEME_DIR, 'tokens.css'), 'utf-8'));
  const skins = [
    { id: ':root (no data-theme)', tokens: {} },
    ...readdirSync(join(THEME_DIR, 'themes'))
      .filter((f) => f.endsWith('.css'))
      .map((f) => ({
        id: f.replace(/\.css$/, ''),
        tokens: parseTokens(readFileSync(join(THEME_DIR, 'themes', f), 'utf-8')),
      })),
  ];

  if (skins.length <= 15) {
    fail(`only ${skins.length} themes discovered, expected more than 15 (guards against a silently empty matrix)`);
  }

  const lightIds = new Set(lightThemeIds());

  for (const { id, tokens } of skins) {
    const paint = (ref) => {
      const v = resolve(ref.name, tokens, base) ?? ref.fallback;
      if (!v) {
        fail(`${id}: no resolvable ${ref.name}`);
        return null;
      }
      if (!/^#[0-9a-fA-F]{3,6}$/.test(v)) {
        fail(`${id}: ${ref.name} is not a hex literal: ${v}`);
        return null;
      }
      return rgbOf(v);
    };
    // Each theme shows its own branch: the light one in light themes,
    // the dark one everywhere else. Non-light themes must keep #00d4ff.
    const isLight = lightIds.has(id);
    const fgOf = (branch, label) => {
      const painted = stationBranchPaint(
        isLight ? branch.light : branch.dark,
        tokens,
        base,
        `${id}: ${label}`,
      );
      if (painted === null) return null; // unresolvable colour already reported
      if (!isLight && painted.hex !== '#00d4ff') {
        fail(`${id}: ${label} shows ${painted.hex}, expected #00d4ff in dark themes`);
      }
      return painted.rgb;
    };
    const colFreqFg = fgOf(colFreqBranches, 'frequency column');
    const sortableHoverFg = fgOf(sortableHoverBranches, 'sortable header hover');
    const pageBtnHoverFg = fgOf(pageBtnHoverBranches, 'page button hover');
    const fetchFg = fgOf(fetchBtnBranches, 'fetch button');
    const tuneFg = fgOf(tuneBtnBranches, 'tune button');
    const modalRgb = paint(modalRef);
    const theadRgb = paint(theadRef);
    const fgs = [colFreqFg, sortableHoverFg, pageBtnHoverFg, fetchFg, tuneFg, modalRgb, theadRgb];
    if (fgs.some((c) => c === null)) continue; // unresolvable colour already reported

    // Frequency column: on the modal card, and in an expanded row (cyan tint).
    const expandedCard = composite(modalRgb, expandedBg);
    // Sortable-header hover sits in the thead surface; page-button hover
    // and the fetch button sit on the modal card.
    const fetchBg = composite(modalRgb, fetchBtnBg);
    // Tune button: inside the expanded detail row (detail tint over card).
    const tuneBg = composite(composite(modalRgb, detailRowBg), tuneBtnBg);
    const pairs = [
      { label: 'frequency column', fg: colFreqFg, bg: modalRgb },
      { label: 'frequency column (expanded row)', fg: colFreqFg, bg: expandedCard },
      { label: 'sortable header hover', fg: sortableHoverFg, bg: theadRgb },
      { label: 'page button hover', fg: pageBtnHoverFg, bg: modalRgb },
      { label: 'fetch button', fg: fetchFg, bg: fetchBg },
      { label: 'tune button (expanded row)', fg: tuneFg, bg: tuneBg },
    ];

    for (const { label, fg, bg } of pairs) {
      const ratio = contrastRgb(fg, bg);
      if (!(ratio >= MIN_RATIO)) { // also fails on NaN
        fail(`${id}: ${label} = ${ratio.toFixed(2)}:1 (minimum is ${MIN_RATIO}:1)`);
      }
    }
  }
}

// ── Check 4: light-theme word contrast on state-coloured surfaces ──────────

function ruleIn(style, file, pattern, what) {
  const m = style.match(pattern);
  if (!m) {
    fail(`${rel(file)}: missing rule matching ${pattern} (${what})`);
    return null;
  }
  return m[1];
}

function colorDeclaration(body, file, what) {
  if (body === null) return null;
  const m = body.match(/(?:^|[;\s{])color:\s*([^;]+);/);
  if (!m) {
    fail(`${rel(file)}: no color declaration in ${what}`);
    return null;
  }
  return m[1].trim();
}

/** Split `light-dark(A, B)` into [A, B] at the top-level comma. */
function lightDarkArgs(expr) {
  const m = expr.match(/^light-dark\(([\s\S]*)\)$/);
  if (!m) return null;
  const inner = m[1];
  let depth = 0;
  for (let i = 0; i < inner.length; i++) {
    const c = inner[i];
    if (c === '(') depth++;
    else if (c === ')') depth--;
    else if (c === ',' && depth === 0) {
      return [inner.slice(0, i).trim(), inner.slice(i + 1).trim()];
    }
  }
  return null;
}

/** Resolve a light-branch expression (a hex literal or a var()) to sRGB. */
function lightBranchRgb(lightExpr, tokens, base, where) {
  let value = lightExpr;
  const vm = lightExpr.match(/^var\(\s*(--[\w-]+)\s*(?:,\s*([\s\S]+?))?\)$/);
  if (vm) {
    value = resolve(vm[1], tokens, base) ?? vm[2]?.trim() ?? null;
  }
  if (!value) {
    fail(`${where}: no resolvable colour in: ${lightExpr}`);
    return null;
  }
  if (!/^#[0-9a-fA-F]{3,6}$/.test(value)) {
    fail(`${where}: not a hex literal: ${value}`);
    return null;
  }
  return rgbOf(value);
}

function surfaceVarRgb(body, file, what, tokens, base, where) {
  if (body === null) return null;
  const m = body.match(/background:\s*var\(\s*(--[\w-]+)\s*(?:,\s*([^)]*))?\)/);
  if (!m) {
    fail(`${rel(file)}: no var() background in ${what}`);
    return null;
  }
  const value = resolve(m[1], tokens, base) ?? m[2]?.trim() ?? null;
  if (!value || !/^#[0-9a-fA-F]{3,6}$/.test(value)) {
    fail(`${where}: no resolvable ${m[1]} (got: ${value})`);
    return null;
  }
  return rgbOf(value);
}

function checkLightWordContrast() {
  const statusStyle = styleOf(STATUSBAR_PATH);
  const hostStyle = styleOf(APP_HOST_PATH);
  const base = parseTokens(readFileSync(join(THEME_DIR, 'tokens.css'), 'utf-8'));
  const ids = lightThemeIds();
  if (ids.length === 0) {
    fail('no light themes found in theme-switcher.ts');
    return;
  }
  const themes = ids.map((id) => {
    let source;
    try {
      source = readFileSync(join(THEMES_DIR, `${id}.css`), 'utf8');
    } catch {
      fail(`light theme '${id}' has no ${id}.css in themes/`);
      return null;
    }
    return { id, tokens: parseTokens(source) };
  }).filter((t) => t !== null);

  const barBody = ruleIn(statusStyle, STATUSBAR_PATH, /\.status-bar\s*\{([^}]*)\}/, 'status bar');
  const cardBody = ruleIn(statusStyle, STATUSBAR_PATH, /\.np-detail\s*\{([^}]*)\}/, 'Now Playing card');
  const overlayBody = ruleIn(hostStyle, APP_HOST_PATH, /\.power-off-overlay\s*\{([^}]*)\}/, 'power-off overlay');
  const overlayTint = (() => {
    if (overlayBody === null) return null;
    const m = overlayBody.match(/background:\s*rgba?\(([^)]*)\)/);
    if (!m) {
      fail(`${rel(APP_HOST_PATH)}: no rgba() background in power-off overlay`);
      return null;
    }
    const nums = m[1].split(',').map((s) => parseFloat(s.trim()));
    return [nums[0], nums[1], nums[2], nums[3] ?? 1];
  })();
  if (barBody === null || cardBody === null || overlayTint === null) return;

  const bgOf = (surface, theme, where) => {
    if (surface === 'status bar') {
      return surfaceVarRgb(barBody, STATUSBAR_PATH, 'status bar', theme.tokens, base, where);
    }
    if (surface === 'Now Playing card') {
      return surfaceVarRgb(cardBody, STATUSBAR_PATH, 'Now Playing card', theme.tokens, base, where);
    }
    const appValue = resolve('--v2-bg-app', theme.tokens, base);
    if (!appValue || !/^#[0-9a-fA-F]{3,6}$/.test(appValue)) {
      fail(`${where}: no resolvable --v2-bg-app (got: ${appValue})`);
      return null;
    }
    return composite(rgbOf(appValue), overlayTint);
  };

  const rules = [
    { file: STATUSBAR_PATH, style: statusStyle, pattern: /\.radio-reason-label\s*\{([^}]*)\}/, label: 'radio reason words', surface: 'status bar' },
    { file: STATUSBAR_PATH, style: statusStyle, pattern: /\.bad-link-label\s*\{([^}]*)\}/, label: 'bad-link words', surface: 'status bar' },
    { file: STATUSBAR_PATH, style: statusStyle, pattern: /\.codec-fallback-label\s*\{([^}]*)\}/, label: 'codec fallback words', surface: 'status bar' },
    { file: STATUSBAR_PATH, style: statusStyle, pattern: /\.np-detail-header\s*\{([^}]*)\}/, label: 'Now Playing station name', surface: 'Now Playing card' },
    { file: APP_HOST_PATH, style: hostStyle, pattern: /\.power-off-label\s*\{([^}]*)\}/, label: 'power-off label', surface: 'power-off backdrop' },
    { file: APP_HOST_PATH, style: hostStyle, pattern: /\.power-off-content\s*\{([^}]*)\}/, label: 'power-off words and icon', surface: 'power-off backdrop' },
    { file: APP_HOST_PATH, style: hostStyle, pattern: /\.power-off-hint\s*\{([^}]*)\}/, label: 'power-off hint', surface: 'power-off backdrop' },
  ];

  for (const rule of rules) {
    const body = ruleIn(rule.style, rule.file, rule.pattern, rule.label);
    const decl = colorDeclaration(body, rule.file, rule.label);
    if (decl === null) continue;
    const args = lightDarkArgs(decl);
    if (!args) {
      fail(
        `${rel(rule.file)}: ${rule.label} does not declare its colour as ` +
          `light-dark() (got: ${decl}) — unreadable in light themes`,
      );
      continue;
    }
    for (const theme of themes) {
      const where = `${theme.id}: ${rule.label}`;
      const fg = lightBranchRgb(args[0], theme.tokens, base, where);
      const bg = bgOf(rule.surface, theme, where);
      if (fg === null || bg === null) continue;
      const ratio = contrastRgb(fg, bg);
      if (!(ratio >= MIN_RATIO)) { // also fails on NaN
        fail(`${where} = ${ratio.toFixed(2)}:1 on the ${rule.surface} (minimum is ${MIN_RATIO}:1)`);
      }
    }
  }
}

// ── Driver ─────────────────────────────────────────────────────────────────

function main() {
  const files = [...walk(SRC)];
  const sources = new Map(files.map((f) => [f, readFileSync(f, 'utf8')]));

  checkNoUndefinedReads(sources, buildDefinitionSet(sources));
  checkLightThemes(sources);
  checkStationListContrast();
  checkLightWordContrast();

  if (failures.length > 0) {
    for (const finding of failures) console.error(`theme-token-check: ${finding}`);
    process.exit(1);
  }

  console.log('theme-token-check: OK');
}

try {
  main();
} catch (err) {
  console.error(`theme-token-check: internal error: ${err && err.stack ? err.stack : err}`);
  process.exit(2);
}

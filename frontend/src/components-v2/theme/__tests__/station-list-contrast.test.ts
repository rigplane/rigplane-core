import { describe, it, expect } from 'vitest';
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';

// MOR-6393: the station list became light in light themes, leaving its cyan
// text unreadable (1.5:1 in nord-light). The named text must reach at least
// 4.5:1 in EVERY theme on its real background.
//
// The colour variables AND the background declarations are read from the two
// components' style blocks, so this test fails if a component changes to an
// unreadable value. Translucent tints are composited over the opaque surface.
//
// Rows dimmed with opacity for off-air stations are out of scope: dimming is
// a deliberate de-emphasis, not a readability defect.

const FRONTEND_SRC = join(__dirname, '..', '..', '..');
const THEME_DIR = join(FRONTEND_SRC, 'components-v2/theme');
const EIBI_PATH = join(FRONTEND_SRC, 'components/spectrum/EiBiBrowser.svelte');
const STATUS_PATH = join(FRONTEND_SRC, 'components-v2/layout/StatusBar.svelte');

function styleOf(path: string): string {
  const source = readFileSync(path, 'utf8');
  return [...source.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)]
    .map((m) => m[1])
    .join('\n');
}

function ruleBody(style: string, pattern: RegExp): string {
  const m = style.match(pattern);
  expect(m, `expected a rule matching ${pattern} `).not.toBeNull();
  return m![1];
}

function colorVar(body: string): string {
  const m = body.match(/color:\s*(var\(--[\w-]+\))/);
  expect(m, `expected a var() color in: ${body.trim().slice(0, 120)}`).not.toBeNull();
  return m![1];
}

function rgbaOf(body: string): [number, number, number, number] {
  const m = body.match(/background:\s*rgba?\(([^)]*)\)/);
  expect(m, `expected an rgba() background in: ${body.trim().slice(0, 120)}`).not.toBeNull();
  const nums = m![1].split(',').map((s) => parseFloat(s.trim()));
  return [nums[0], nums[1], nums[2], nums[3] ?? 1];
}

function bgVar(body: string): string {
  const m = body.match(/background:\s*(var\(--[\w-]+\)[^;]*)/);
  expect(m, `expected a var() background in: ${body.trim().slice(0, 120)}`).not.toBeNull();
  return m![1];
}

function parseTokens(text: string): Record<string, string> {
  const out: Record<string, string> = {};
  const re = /(--[\w-]+):\s*([^;]+);/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) out[m[1]] = m[2].trim();
  return out;
}

/** Resolve a custom property through `var()` indirection, theme over base. */
function resolve(
  name: string,
  theme: Record<string, string>,
  base: Record<string, string>,
  depth = 0,
): string | null {
  if (depth > 8) return null;
  const value = theme[name] ?? base[name];
  if (!value) return null;
  const ref = value.match(/^var\(\s*(--[\w-]+)\s*(?:,\s*([\s\S]+))?\)$/);
  if (!ref) return value;
  return resolve(ref[1], theme, base, depth + 1) ?? ref[2]?.trim() ?? null;
}

function rgbOf(hex: string): [number, number, number] {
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
function composite(
  bg: [number, number, number],
  tint: [number, number, number, number],
): [number, number, number] {
  const a = tint[3];
  return [
    tint[0] * a + bg[0] * (1 - a),
    tint[1] * a + bg[1] * (1 - a),
    tint[2] * a + bg[2] * (1 - a),
  ];
}

function luminanceRgb([r, g, b]: [number, number, number]): number {
  const chan = (v: number) => {
    const s = v / 255;
    return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b);
}

function contrastRgb(
  fg: [number, number, number],
  bg: [number, number, number],
): number {
  const hi = luminanceRgb(fg);
  const lo = luminanceRgb(bg);
  const [a, b] = hi > lo ? [hi, lo] : [lo, hi];
  return (a + 0.05) / (b + 0.05);
}

const eibiStyle = styleOf(EIBI_PATH);
const statusStyle = styleOf(STATUS_PATH);

// ── Pinned component declarations (fail on an unreadable change) ──
const colFreqColor = colorVar(ruleBody(eibiStyle, /\.col-freq\s*\{([^}]*)\}/));
const sortableHoverColor = colorVar(
  ruleBody(eibiStyle, /\.eibi-table\s+th\.sortable:hover\s*\{([^}]*)\}/),
);
const pageBtnHoverColor = colorVar(
  ruleBody(eibiStyle, /\.page-btn:hover:not\(:disabled\)\s*\{([^}]*)\}/),
);
const fetchBtnColor = colorVar(
  ruleBody(eibiStyle, /\.eibi-fetch-btn\s*\{([^}]*)\}/),
);
const tuneBtnColor = colorVar(
  ruleBody(eibiStyle, /\.tune-btn\s*\{([^}]*)\}/),
);
const npLiveColor = colorVar(ruleBody(statusStyle, /\.np-live\s*\{([^}]*)\}/));

const modalBg = bgVar(ruleBody(eibiStyle, /\.eibi-modal\s*\{([^}]*)\}/));
const theadBg = bgVar(ruleBody(eibiStyle, /\.eibi-table\s+thead\s*\{([^}]*)\}/));
const expandedBg = rgbaOf(
  ruleBody(eibiStyle, /\.station-row\.expanded\s*\{([^}]*)\}/),
);
const detailRowBg = rgbaOf(ruleBody(eibiStyle, /\.detail-row\s+td\s*\{([^}]*)\}/));
const fetchBtnBg = rgbaOf(ruleBody(eibiStyle, /\.eibi-fetch-btn\s*\{([^}]*)\}/));
const tuneBtnBg = rgbaOf(ruleBody(eibiStyle, /\.tune-btn\s*\{([^}]*)\}/));
const statusBarBg = bgVar(ruleBody(statusStyle, /\.status-bar\s*\{([^}]*)\}/));
const nowPlayingBg = rgbaOf(ruleBody(statusStyle, /\.now-playing\s*\{([^}]*)\}/));
const npLiveBg = rgbaOf(ruleBody(statusStyle, /\.np-live\s*\{([^}]*)\}/));

describe('MOR-6393: station list and LIVE mark clear 4.5:1 in every theme', () => {
  it('components read the pinned tokens and surfaces', () => {
    // Text colours: the S meter colour for list text, the cyan badge colour
    // for text on a cyan tint of its own, the SWR green for the LIVE mark.
    expect(colFreqColor).toBe('var(--v2-meter-source-s-text)');
    expect(sortableHoverColor).toBe('var(--v2-meter-source-s-text)');
    expect(pageBtnHoverColor).toBe('var(--v2-meter-source-s-text)');
    expect(fetchBtnColor).toBe('var(--v2-badge-cyan-text)');
    expect(tuneBtnColor).toBe('var(--v2-badge-cyan-text)');
    expect(npLiveColor).toBe('var(--v2-meter-source-swr-text)');
    // Surfaces: the modal and its header on the card, the status bar on the
    // darkest surface; tints stay the composited cyan/green/violet values.
    expect(modalBg).toContain('var(--v2-bg-card)');
    expect(theadBg).toContain('var(--v2-bg-card)');
    expect(statusBarBg).toContain('var(--v2-bg-darkest)');
    expect(expandedBg).toEqual([0, 212, 255, 0.03]);
    expect(detailRowBg).toEqual([0, 212, 255, 0.03]);
    expect(fetchBtnBg).toEqual([0, 212, 255, 0.1]);
    expect(tuneBtnBg).toEqual([0, 212, 255, 0.15]);
    expect(nowPlayingBg).toEqual([192, 132, 252, 0.08]);
    expect(npLiveBg).toEqual([74, 222, 128, 0.15]);
  });

  const base = parseTokens(readFileSync(join(THEME_DIR, 'tokens.css'), 'utf-8'));
  const skins: Array<{ id: string; tokens: Record<string, string> }> = [
    { id: ':root (no data-theme)', tokens: {} },
    ...readdirSync(join(THEME_DIR, 'themes'))
      .filter((f) => f.endsWith('.css'))
      .map((f) => ({
        id: f.replace(/\.css$/, ''),
        tokens: parseTokens(
          readFileSync(join(THEME_DIR, 'themes', f), 'utf-8'),
        ),
      })),
  ];

  it('every theme file is discovered (guards against a silently empty matrix)', () => {
    expect(skins.length).toBeGreaterThan(15);
  });

  const MIN_RATIO = 4.5;

  for (const { id, tokens } of skins) {
    it(`${id}: station text and LIVE mark are >= ${MIN_RATIO}:1`, () => {
      const text = (name: string): [number, number, number] => {
        const v = resolve(name, tokens, base);
        expect(v, `${id} has no resolvable ${name}`).toBeTruthy();
        expect(v!, `${id} ${name} is not a hex literal`).toMatch(/^#[0-9a-fA-F]{3,6}$/);
        return rgbOf(v!);
      };
      const cardHex = resolve('--v2-bg-card', tokens, base)!;
      const darkestHex = resolve('--v2-bg-darkest', tokens, base)!;
      expect(cardHex, `${id} has no resolvable --v2-bg-card`).toMatch(/^#[0-9a-fA-F]{3,6}$/);
      expect(darkestHex, `${id} has no resolvable --v2-bg-darkest`).toMatch(
        /^#[0-9a-fA-F]{3,6}$/,
      );
      const cardRgb = rgbOf(cardHex);
      const darkestRgb = rgbOf(darkestHex);

      const sText = text('--v2-meter-source-s-text');
      const badgeCyan = text('--v2-badge-cyan-text');
      const swrText = text('--v2-meter-source-swr-text');

      // Frequency column: on the card, and in an expanded row (cyan tint).
      // Sortable-header hover and page-button hover share the card surface.
      const expandedCard = composite(cardRgb, expandedBg);
      // Fetch button: cyan badge text on its own cyan tint over the card.
      const fetchBg = composite(cardRgb, fetchBtnBg);
      // Tune button: inside the expanded detail row (detail tint over card).
      const tuneBg = composite(composite(cardRgb, detailRowBg), tuneBtnBg);
      // LIVE mark: green tint over the now-playing tint over the status bar.
      const liveBg = composite(
        composite(darkestRgb, nowPlayingBg),
        npLiveBg,
      );

      const pairs: Array<{ label: string; fg: [number, number, number]; bg: [number, number, number] }> = [
        { label: 'frequency column', fg: sText, bg: cardRgb },
        { label: 'frequency column (expanded row)', fg: sText, bg: expandedCard },
        { label: 'sortable header hover', fg: sText, bg: cardRgb },
        { label: 'page button hover', fg: sText, bg: cardRgb },
        { label: 'fetch button', fg: badgeCyan, bg: fetchBg },
        { label: 'tune button (expanded row)', fg: badgeCyan, bg: tuneBg },
        { label: 'LIVE mark', fg: swrText, bg: liveBg },
      ];

      for (const { label, fg, bg } of pairs) {
        const ratio = contrastRgb(fg, bg);
        expect(
          ratio,
          `${id}: ${label} = ${ratio.toFixed(2)}:1 (minimum is ${MIN_RATIO}:1)`,
        ).toBeGreaterThanOrEqual(MIN_RATIO);
      }
    });
  }
});

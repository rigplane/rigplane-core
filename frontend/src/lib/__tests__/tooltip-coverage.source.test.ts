import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';

// Every control that is not self-explanatory needs a floating tooltip on
// hover. This test scans Svelte sources for controls without one and keeps
// two reviewed lists: obvious controls that need no tooltip, and today's
// gaps (the baseline, which may only shrink). A literal English title is a
// gap of its own: the Russian and Japanese interface shows it untranslated.
//
// No shared Svelte-fragment walker exists in the tests (the transmit
// capabilities source test carries its own local walk), so this file walks
// the fragment itself. Counts come from AST nodes, not rendered instances:
// an {#each} block counts once per template node.

const testDirectory = dirname(fileURLToPath(import.meta.url));
const sourceDirectory = resolve(testDirectory, '../..');

const sources = Object.fromEntries(Object.entries(import.meta.glob<string>(
  ['../../**/*.svelte', '!../../**/__tests__/**', '!../../**/*.test.*', '!../../**/*.spec.*'],
  { query: '?raw', import: 'default', eager: true },
)).map(([path, source]) => {
  const rel = relative(sourceDirectory, resolve(testDirectory, path));
  return [`../../${rel}`, source];
}));

// Component usages checked for a title prop: each renders an interactive
// element (or tooltip host) of its own. Anything else taking a title prop
// is a heading or dialog label, not a tooltip (CollapsiblePanel renders its
// title as visible header text; FrequencyEntryDialog as dialog heading).
const CONTROL_COMPONENTS = new Set([
  'HardwareButton', 'HardwarePlainButton', 'FillButton', 'DotButton',
  'ControlButton', 'StatusIndicator', 'ScopeFlatKey', 'ValueControl',
  'SegmentedButton', 'StatusBadge', 'AttenuatorControl',
]);
const NATIVE_CONTROLS = new Set(['button', 'input', 'select', 'textarea', 'summary']);
const INTERACTIVE_ROLES = new Set(['button', 'switch', 'slider', 'checkbox',
  'radio', 'tab', 'menuitem', 'option', 'combobox', 'spinbutton']);
const HANDLER_ATTRS = ['onclick', 'onchange', 'oninput', 'onpointerdown',
  'onpointerup', 'binding', 'seat', 'value'];

// This audit covers the main window. Settings, dialogs, the menus and other
// windows below are being rebuilt with shared interface elements (MOR-6181)
// and get their tooltips there; each joins the audit when it is rebuilt.
const OTHER_WINDOWS = [
  'components-v2/controls/InstallPrompt.svelte',
  'components-v2/controls/SpectrumPreferences.svelte',
  'components-v2/controls/ThemePicker.svelte',
  'components-v2/controls/TxInputDeviceControl.svelte',
  'components-v2/controls/TxMicProcessingControl.svelte',
  'components-v2/controls/WorkspaceImportExport.svelte',
  'components-v2/controls/WorkspaceSettingsPanel.svelte',
  'components-v2/dialogs/ConfirmDialog.svelte',
  'components-v2/dialogs/SendReportDialog.svelte',
  'components-v2/layout/KeyboardHandler.svelte',
  'components/spectrum/EiBiBrowser.svelte',
  'lib/local-extensions/LocalExtensionsHost.svelte',
  'semantic/FrequencyEntryDialog.svelte',
  'semantic/MemorySurface.svelte',
  'semantic/RadioMemoryList.svelte',
];

// Pass-through renderers only forward the caller's title prop, so they are
// not checked inside; their callers are. Demos are not product UI.
function isScanned(path: string): boolean {
  if (!path.endsWith('.svelte')) return false;
  if (OTHER_WINDOWS.some((name) => path === `../../${name}`)) return false;
  if (path.endsWith('/ControlButtonDemo.svelte')) return false;
  if (path.endsWith('/ValueControlLab.svelte')) return false;
  if (path.includes('/lib/Button/')) return false;
  return !(/\/value-control\//u.test(path)
    && (/Renderer\.svelte$/u.test(path) || /\/skins\//u.test(path)));
}
const product = Object.entries(sources).filter(([path]) => isScanned(path));

type Node = {
  type?: string; name?: string; start?: number; end?: number;
  attributes?: Node[]; fragment?: { nodes?: Node[] }; expression?: Node;
  value?: unknown; data?: string; [key: string]: unknown;
};
const isNode = (value: unknown): value is Node =>
  !!value && typeof value === 'object' && 'type' in value;
const attrSource = (attr: Node, source: string) =>
  source.slice(attr.start ?? 0, attr.end ?? 0).replace(/\s+/gu, ' ').trim();
const lineOf = (source: string, offset: number) => source.slice(0, offset).split('\n').length;
const findAttr = (attrs: Node[], names: string[]) =>
  attrs.find((attr) => attr.type === 'Attribute' && names.includes(attr.name ?? ''));
const attrParts = (attr: Node): Node[] => {
  if (attr.value === true || attr.value === undefined || attr.value === null) return [];
  return (Array.isArray(attr.value) ? attr.value : [attr.value]).filter(isNode);
};

// A template literal carries real tooltip text when anything remains outside
// its ${...} spans; ${...} may nest one level (ternaries).
function templateHasText(tpl: string): boolean {
  let depth = 0;
  let out = '';
  for (let i = 0; i < tpl.length; i++) {
    const ch = tpl[i];
    if (ch === '$' && tpl[i + 1] === '{') { depth++; i++; continue; }
    if (ch === '{' && depth > 0) { depth++; continue; }
    if (ch === '}' && depth > 0) { depth--; continue; }
    if (depth === 0) out += ch;
  }
  return out.replace(/`/gu, '').trim() !== '';
}

// A title that can only ever be a disabled reason or a keyboard shortcut is
// not a tooltip (title={reason ?? text} counts). Member bases are folded so
// title={choice.reason} and title={availability.reason} read as reasons;
// a translation helper call (t(...)/moreText(...)) always reads as text.
function isReasonOrShortcutOnly(expr: string): boolean {
  const templates = expr.match(/`(?:[^`\\]|\\.)*`/gsu) ?? [];
  if (templates.some(templateHasText)) return false;
  const code = expr.replace(/'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|`(?:[^`\\]|\\.)*`/gsu, "''");
  if (/\b(t|moreText)\s*\(/u.test(code)) return false;
  const flat = code.replace(
    /\b[A-Za-z_$][\w$]*\.(reason|reasons|disabledReason|shortcutHint|shortcut|hint)\b/giu, '$1');
  const ids = [...flat.matchAll(/[A-Za-z_$][\w$]*/gu)].map((match) => match[0])
    .filter((id) => !['undefined', 'null', 'true', 'false'].includes(id));
  if (ids.length === 0) return true;
  return ids.every((id) => /reason|shortcut|hint|disabled/iu.test(id));
}

type TitleVerdict = 'none' | 'counts' | { literal: string };
function classifyTitle(attr: Node, source: string): TitleVerdict {
  const parts = attrParts(attr);
  if (parts.length === 0) return 'none';
  const texts = parts.filter((part) => part.type === 'Text');
  const exprs = parts.filter((part) => part.type === 'ExpressionTag');
  const literalText = texts.map((part) => part.data ?? '').join('');
  if (exprs.length === 0) {
    if (literalText.trim() === '') return 'none';
    return { literal: literalText.replace(/\s+/gu, ' ').trim() };
  }
  if (literalText.trim() !== '') return 'counts';
  if (exprs.length === 1) {
    const single = exprs[0].expression;
    if (single?.type === 'Literal' && typeof single.value === 'string') {
      return single.value.trim() === '' ? 'none' : { literal: single.value };
    }
    if (single?.type === 'TemplateLiteral') {
      const quasis = (single.quasis ?? []) as Node[];
      const cooked = quasis.map((quasi) => {
        const cookedValue = (quasi.value as { cooked?: string } | undefined)?.cooked;
        return cookedValue ?? '';
      }).join('');
      if (((single.expressions ?? []) as unknown[]).length === 0) {
        return cooked.trim() === '' ? 'none' : { literal: cooked };
      }
    }
  }
  const combined = exprs.map((tag) =>
    source.slice((tag.start ?? 0) + 1, (tag.end ?? 0) - 1).trim());
  return isReasonOrShortcutOnly(combined.join(' ?? ')) ? 'none' : 'counts';
}

function isControl(node: Node, source: string): boolean {
  if (node.type === 'Component') return CONTROL_COMPONENTS.has(node.name ?? '');
  if (node.type !== 'RegularElement') return false;
  if (!NATIVE_CONTROLS.has(node.name ?? '')) {
    const role = findAttr(node.attributes ?? [], ['role']);
    if (!role) return false;
    const words = attrParts(role).map((part) => part.type === 'Text'
      ? part.data ?? ''
      : source.slice((part.start ?? 0) + 1, (part.end ?? 0) - 1)).join(' ');
    return words.split(/[^A-Za-z]+/u).some((word) => INTERACTIVE_ROLES.has(word.toLowerCase()));
  }
  if (node.name === 'input') {
    const type = findAttr(node.attributes ?? [], ['type']);
    const parts = type ? attrParts(type) : [];
    const hidden = parts.length > 0 && parts.every((part) => part.type === 'Text')
      && parts.map((part) => part.data ?? '').join('').toLowerCase() === 'hidden';
    if (hidden) return false;
  }
  return true;
}

// Stable identity without line numbers: data-testid, else aria-label/label,
// else the visible label (element content or passed snippet), else handler.
function controlKey(node: Node, source: string): string {
  const attrs = node.attributes ?? [];
  const testid = findAttr(attrs, ['data-testid']);
  if (testid) return `${node.name} ${attrSource(testid, source)}`;
  const label = findAttr(attrs, ['aria-label', 'ariaLabel', 'label']);
  if (label) return `${node.name} ${attrSource(label, source)}`;
  const kids = (node.fragment?.nodes ?? []).filter((kid) => kid.type !== 'Comment');
  const nested = kids.some((kid) =>
    ['RegularElement', 'Component', 'SnippetBlock'].includes(kid.type ?? ''));
  if (!nested && kids.length > 0) {
    const inner = source.slice(kids[0].start ?? 0, kids[kids.length - 1].end ?? 0)
      .replace(/\s+/gu, ' ').trim().slice(0, 80);
    if (inner !== '') return `${node.name} ${inner}`;
  }
  const handler = findAttr(attrs, HANDLER_ATTRS);
  if (handler) return `${node.name} ${attrSource(handler, source)}`;
  return `${node.name} (no identity)`;
}

type Finding = { key: string; line: number };
type LiteralFinding = { title: string; line: number };

// A control has a tooltip when it, or an ancestor element in the same
// component, has a title that counts. A component outside CONTROL_COMPONENTS
// may take a title prop that is a heading, not a tooltip, so its own title
// neither covers snippet children nor counts as their tooltip gap. A literal
// title is only a gap when it sits on a control or above one: visible
// headings are not tooltips.
function collectControls(source: string): { untitled: Finding[]; literals: LiteralFinding[] } {
  const untitled: Finding[] = [];
  const literals: LiteralFinding[] = [];
  function visit(node: unknown, covered: boolean): boolean {
    if (Array.isArray(node)) return node.map((child) => visit(child, covered)).some(Boolean);
    if (!isNode(node)) return false;
    if (node.type !== 'RegularElement' && node.type !== 'Component') {
      return Object.entries(node).filter(([key]) => key !== 'attributes')
        .map(([, child]) => visit(child, covered)).some(Boolean);
    }
    let now = covered;
    let literal: string | null = null;
    const title = findAttr(node.attributes ?? [], ['title']);
    if (title) {
      const verdict = classifyTitle(title, source);
      if (verdict === 'counts') now = true;
      else if (verdict !== 'none') { now = true; literal = verdict.literal; }
    }
    const own = isControl(node, source);
    const opaque = node.type === 'Component' && !CONTROL_COMPONENTS.has(node.name ?? '');
    const below = Object.entries(node).filter(([key]) => key !== 'attributes')
      .map(([, child]) => visit(child, opaque ? covered : now)).some(Boolean);
    if (opaque) return own || below;
    if (own && !now) {
      untitled.push({ key: controlKey(node, source), line: lineOf(source, node.start ?? 0) });
    }
    if (literal !== null && (own || below)) {
      literals.push({ title: literal, line: lineOf(source, node.start ?? 0) });
    }
    return own || below;
  }
  visit(parse(source, { modern: true }).fragment, false);
  return { untitled, literals };
}

function aggregate(findings: Finding[]): Map<string, { count: number; lines: number[] }> {
  const byKey = new Map<string, { count: number; lines: number[] }>();
  for (const finding of findings) {
    const slot = byKey.get(finding.key) ?? { count: 0, lines: [] };
    slot.count += 1;
    slot.lines.push(finding.line);
    byKey.set(finding.key, slot);
  }
  return byKey;
}

type TooltipList = Record<string, Record<string, { count: number; reason: string }>>;
function readList(name: string): TooltipList {
  return JSON.parse(readFileSync(resolve(testDirectory, name), 'utf8')) as TooltipList;
}
const obvious = readList('tooltip-coverage.obvious.json');
const baseline = readList('tooltip-coverage.baseline.json');
const literalBaseline = readList('tooltip-coverage.literals.json');
const listed = (path: string): Record<string, { count: number; reason: string }> =>
  ({ ...obvious[path], ...baseline[path] });

// The baseline may only shrink and no list may go stale: every untitled
// control must be listed (without exceeding its count) and every entry must
// still match a control. Failure messages name the file, line and key.
function listFailures(
  path: string,
  actual: Map<string, { count: number; lines: number[] }>,
  expected: Record<string, { count: number; reason: string }>,
  heal: (key: string) => string,
): string[] {
  const failures: string[] = [];
  for (const [key, found] of actual) {
    const entry = expected[key];
    const where = `${path}:${found.lines.join(',')}`;
    if (!entry) {
      const missing = `${where}: control ${key} has no tooltip and is in neither list.`;
      failures.push(`${missing} ${heal(key)}`);
    } else if (found.count > entry.count) {
      failures.push(`${where}: control ${key} appears ${found.count}x but`
        + ` the list allows ${entry.count}x. Add a tooltip or raise the count after review.`);
    }
  }
  for (const key of Object.keys(expected)) {
    if (!actual.has(key)) {
      failures.push(`${path}: list entry ${key} matches no control.`
        + ' Remove it so the lists cannot go stale.');
    }
  }
  return failures;
}

function literalFailures(path: string, actual: LiteralFinding[]): string[] {
  const byTitle = new Map<string, { count: number; lines: number[] }>();
  for (const finding of actual) {
    const slot = byTitle.get(finding.title) ?? { count: 0, lines: [] };
    slot.count += 1;
    slot.lines.push(finding.line);
    byTitle.set(finding.title, slot);
  }
  const heal = (title: string) => 'Route the title through t()/moreText()'
    + ` or another translation helper, or add "${title}" to the literal baseline.`;
  return listFailures(path, byTitle, literalBaseline[path] ?? {}, heal);
}

describe('tooltip coverage', () => {
  it('loads only scanned production sources', () => {
    expect(product.length).toBeGreaterThan(0);
    expect(product.every(([path]) => isScanned(path))).toBe(true);
    expect(sources['../../components-v2/layout/RadioLayout.svelte']).toBeDefined();
  });

  it('keeps the list of other windows current', () => {
    expect(OTHER_WINDOWS.filter((name) => !sources[`../../${name}`])).toEqual([]);
  });

  it.each(product.filter(([path]) => path.endsWith('.svelte')))(
    '%s gives every control a tooltip or a list entry',
    (path, source) => {
      const { untitled } = collectControls(source);
      const heal = (key: string) =>
        'Give it a tooltip, or add the key to the obvious list (with a reason)'
        + ` or the baseline: ${key}.`;
      expect(listFailures(path, aggregate(untitled), listed(path), heal)).toEqual([]);
    },
  );

  it.each(product.filter(([path]) => path.endsWith('.svelte')))(
    '%s routes every tooltip title through a translation helper or lists it',
    (path, source) => {
      const { literals } = collectControls(source);
      expect(literalFailures(path, literals)).toEqual([]);
    },
  );

  it('keeps every listed file and reason in the audit', () => {
    for (const list of [obvious, baseline, literalBaseline]) {
      for (const [path, entries] of Object.entries(list)) {
        expect(sources[path] ?? null, path).not.toBeNull();
        expect(isScanned(path), path).toBe(true);
        for (const [key, entry] of Object.entries(entries)) {
          expect(entry.count, `${path}: ${key}`).toBeGreaterThan(0);
          expect(entry.reason.trim().length, `${path}: ${key}`).toBeGreaterThan(0);
        }
      }
    }
  });

  it('reports a new button without a title', () => {
    const { untitled, literals } = collectControls('<button onclick={perform}>TX</button>');
    expect(untitled).toEqual([{ key: 'button TX', line: 1 }]);
    expect(literals).toEqual([]);
  });

  it('reports nothing for a titled button', () => {
    const titled = "<button title={t('core.tx.hold')} onclick={perform}>TX</button>";
    expect(collectControls(titled)).toEqual({ untitled: [], literals: [] });
  });

  it('reports a disabled-reason-only title', () => {
    const source = '<button title={disabled ? disabledReason : undefined}'
      + ' onclick={perform}>TX</button>';
    const { untitled } = collectControls(source);
    expect(untitled).toEqual([{ key: 'button TX', line: 1 }]);
  });

  it('reports a shortcut-only title', () => {
    const source = '<button title={clearShortcut} onclick={perform}>CLEAR</button>';
    const { untitled } = collectControls(source);
    expect(untitled.map((finding) => finding.key)).toEqual(['button CLEAR']);
  });

  it('lets a reason combined with text count', () => {
    const source = '<button title={reason ?? label} onclick={perform}>TX</button>';
    expect(collectControls(source).untitled).toEqual([]);
  });

  it('lets an ancestor title cover a control, but not a foreign heading', () => {
    const covered = '<div title={t("core.tx.hold")}><button onclick={perform}>TX</button></div>';
    expect(collectControls(covered).untitled).toEqual([]);
    const headed = '<Panel title="BAND"><button onclick={perform}>TX</button></Panel>';
    expect(collectControls(headed).untitled.map((finding) => finding.line)).toEqual([1]);
  });

  it('reports a literal English title and a stale list entry', () => {
    const { literals } = collectControls('<button title="Unkey transmitter">UNKEY</button>');
    expect(literals).toEqual([{ title: 'Unkey transmitter', line: 1 }]);
    const empty = new Map<string, { count: number; lines: number[] }>();
    const stale = listFailures(
      '../../x.svelte', empty, { 'button x': { count: 1, reason: 'r' } }, (key) => key);
    expect(stale).toEqual([
      '../../x.svelte: list entry button x matches no control.'
      + ' Remove it so the lists cannot go stale.',
    ]);
  });

  it('reports a control that exceeds its listed count', () => {
    const actual = new Map([['button x', { count: 2, lines: [3, 9] }]]);
    const failures = listFailures(
      '../../x.svelte', actual, { 'button x': { count: 1, reason: 'r' } }, (key) => key);
    expect(failures).toEqual([
      '../../x.svelte:3,9: control button x appears 2x but the list allows 1x.'
      + ' Add a tooltip or raise the count after review.',
    ]);
  });
});

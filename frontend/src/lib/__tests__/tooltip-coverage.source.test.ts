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
//
// Limits (MOR-6184): this is a rough ratchet. It catches a new button with no
// title. It can miss a title that is only a disabled reason behind a
// variable, clickable digits, and a same-label swap.

const testDirectory = dirname(fileURLToPath(import.meta.url));
const sourceDirectory = resolve(testDirectory, '../..');

// Vite supplies forward-slash keys, but a Windows checkout of the same tree
// reports backslashes from path.relative: normalise so the committed lists
// (and the OTHER_WINDOWS exclusions below) match on either separator.
const toSourceKey = (path: string): string =>
  `../../${relative(sourceDirectory, resolve(testDirectory, path)).replace(/\\/gu, '/')}`;

const sources = Object.fromEntries(Object.entries(import.meta.glob<string>(
  ['../../**/*.svelte', '!../../**/__tests__/**', '!../../**/*.test.*', '!../../**/*.spec.*'],
  { query: '?raw', import: 'default', eager: true },
)).map(([path, source]) => [toSourceKey(path), source]));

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

// A title counts only when it can show real descriptive text. The value of a
// title expression comes from its result positions: ternary and logic
// branches (the right side of &&), call return values (named by the callee)
// and member results. Call arguments only feed a helper and condition tests
// never render, so neither contributes text. A folded X.reason-style member
// reads as a reason even through deeper chains (x.y.availability.reason).
// Literal English words in those positions are recorded as findings of their
// own: mixed attribute text ("Scope mode: {label}"), template quasis and
// result-branch strings. A template made only of translated expressions and
// punctuation is not a finding.
const REASON_PROP = /reason|shortcut|hint|disabled/iu;
const WORD = /[A-Za-z]/u;
const VALUELESS = new Set(['undefined', 'null', 'true', 'false']);

function collectTitleValues(
  node: unknown, result: boolean, tokens: string[], literals: string[],
): void {
  if (Array.isArray(node)) {
    node.forEach((child) => collectTitleValues(child, result, tokens, literals));
    return;
  }
  if (!isNode(node)) return;
  switch (node.type) {
    case 'Identifier':
      if (result && !VALUELESS.has(node.name ?? '')) tokens.push(node.name ?? '');
      return;
    case 'Literal':
      if (result && typeof node.value === 'string' && WORD.test(node.value)) {
        literals.push(node.value.replace(/\s+/gu, ' ').trim());
      }
      return;
    case 'TemplateLiteral': {
      if (result) {
        for (const quasi of ((node.quasis ?? []) as Node[])) {
          const cooked = (quasi.value as { cooked?: string } | undefined)?.cooked ?? '';
          if (WORD.test(cooked)) literals.push(cooked.replace(/\s+/gu, ' ').trim());
        }
      }
      collectTitleValues(node.expressions, result, tokens, literals);
      return;
    }
    case 'ConditionalExpression':
      collectTitleValues(node.test, false, tokens, literals);
      collectTitleValues(node.consequent, result, tokens, literals);
      collectTitleValues(node.alternate, result, tokens, literals);
      return;
    case 'LogicalExpression':
      collectTitleValues(node.left, node.operator === '&&' ? false : result, tokens, literals);
      collectTitleValues(node.right, result, tokens, literals);
      return;
    case 'CallExpression': {
      if (result) {
        const callee = node.callee;
        if (isNode(callee) && callee.type === 'Identifier' && !VALUELESS.has(callee.name ?? '')) {
          tokens.push(callee.name ?? '');
        } else {
          collectTitleValues(callee, true, tokens, literals);
        }
      } else {
        collectTitleValues(node.callee, false, tokens, literals);
      }
      collectTitleValues(node.arguments, false, tokens, literals);
      return;
    }
    case 'MemberExpression': {
      const prop = node.property;
      const propName = isNode(prop) && prop.type === 'Identifier' && !node.computed
        ? prop.name ?? '' : '';
      if (REASON_PROP.test(propName)) {
        if (result) tokens.push(propName);
        return;
      }
      collectTitleValues(node.object, result, tokens, literals);
      if (node.computed) collectTitleValues(prop, false, tokens, literals);
      return;
    }
    default:
      for (const child of Object.values(node)) collectTitleValues(child, result, tokens, literals);
  }
}

type TitleVerdict = { covered: boolean; literals: string[] };
function classifyTitle(attr: Node, source: string): TitleVerdict {
  const none: TitleVerdict = { covered: false, literals: [] };
  const parts = attrParts(attr);
  if (parts.length === 0) return none;
  const texts = parts.filter((part) => part.type === 'Text');
  const exprs = parts.filter((part) => part.type === 'ExpressionTag');
  if (exprs.length === 0) {
    const literalText = texts.map((part) => part.data ?? '').join('');
    if (literalText.trim() === '') return none;
    return { covered: true, literals: [literalText.replace(/\s+/gu, ' ').trim()] };
  }
  const literals: string[] = [];
  for (const part of texts) {
    const text = part.data ?? '';
    if (WORD.test(text)) literals.push(text.replace(/\s+/gu, ' ').trim());
  }
  const tags = exprs.map((tag) => tag.expression).filter(isNode);
  const tokens: string[] = [];
  for (const tag of tags) collectTitleValues(tag, true, tokens, literals);
  if (literals.length > 0) return { covered: true, literals };
  const combined = exprs.map((tag) =>
    source.slice((tag.start ?? 0) + 1, (tag.end ?? 0) - 1).trim()).join(' ?? ')
    .replace(/'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|`(?:[^`\\]|\\.)*`/gsu, "''");
  if (/\b(t|moreText)\s*\(/u.test(combined)) return { covered: true, literals: [] };
  return tokens.every((id) => REASON_PROP.test(id))
    ? none : { covered: true, literals: [] };
}

// A shared control imported under another name still renders the shared
// control: resolve the local import binding back to the component.
function controlAliases(root: Node): Set<string> {
  const aliases = new Set<string>();
  const visitImport = (node: unknown): void => {
    if (Array.isArray(node)) { node.forEach(visitImport); return; }
    if (!isNode(node)) return;
    if (node.type === 'ImportDeclaration') {
      const from = isNode(node.source) ? node.source.value : undefined;
      const base = typeof from === 'string' ? from.split('/').pop()?.replace(/\.svelte$/u, '') : '';
      for (const spec of ((node.specifiers ?? []) as unknown[])) {
        if (!isNode(spec)) continue;
        const local = isNode(spec.local) && spec.local.type === 'Identifier' ? spec.local.name : '';
        if (!local || local === base) continue;
        if (spec.type === 'ImportSpecifier') {
          const imported = spec.imported;
          const importedName = typeof imported === 'string'
            ? imported : isNode(imported) && imported.type === 'Identifier' ? imported.name : '';
          if (importedName && CONTROL_COMPONENTS.has(importedName ?? '')) aliases.add(local ?? '');
        } else if (spec.type === 'ImportDefaultSpecifier') {
          if (base && CONTROL_COMPONENTS.has(base)) aliases.add(local ?? '');
        }
      }
      return;
    }
    for (const child of Object.values(node)) visitImport(child);
  };
  visitImport(root.module);
  visitImport(root.instance);
  return aliases;
}

function isControl(node: Node, source: string, aliases: Set<string>): boolean {
  if (node.type === 'Component') {
    return CONTROL_COMPONENTS.has(node.name ?? '') || aliases.has(node.name ?? '');
  }
  if (node.type !== 'RegularElement') return false;
  if (node.name === 'a') return findAttr(node.attributes ?? [], ['href']) !== undefined;
  if (!NATIVE_CONTROLS.has(node.name ?? '')) {
    const role = findAttr(node.attributes ?? [], ['role']);
    if (!role) return false;
    const words = attrParts(role).map((part) => part.type === 'Text'
      ? part.data ?? ''
      : source.slice((part.start ?? 0) + 1, (part.end ?? 0) - 1)).join(' ');
    const wordList = words.split(/[^A-Za-z]+/u).map((word) => word.toLowerCase());
    if (wordList.some((word) => INTERACTIVE_ROLES.has(word))) return true;
    // The spectrum/waterfall resize handle is a focusable separator with
    // pointer and key handlers: invisible to the role list, but draggable.
    if (!wordList.includes('separator')) return false;
    const attrs = node.attributes ?? [];
    return findAttr(attrs, ['tabindex']) !== undefined
      && attrs.some((attr) => attr.type === 'Attribute' && (attr.name ?? '').startsWith('on'));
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

// An explicitly emptied title (title="", a bare title or title={''})
// removes the inherited coverage: the browser shows no tooltip there.
// Attribute spreads are never resolved, so they neither grant nor remove
// coverage on their own.
function isExplicitEmptyTitle(attr: Node): boolean {
  const parts = attrParts(attr);
  if (parts.length === 0) return true;
  if (parts.every((part) => part.type === 'Text')) {
    return parts.map((part) => part.data ?? '').join('').trim() === '';
  }
  if (parts.length === 1 && parts[0].type === 'ExpressionTag') {
    const single = parts[0].expression;
    return isNode(single) && single.type === 'Literal' && typeof single.value === 'string'
      && single.value.trim() === '';
  }
  return false;
}

// A control has a tooltip when it, or an ancestor element in the same
// component, has a title that counts. A component outside CONTROL_COMPONENTS
// may take a title prop that is a heading, not a tooltip, so its own title
// neither covers snippet children nor counts as their tooltip gap. A literal
// title is only a gap when it sits on a control or above one: visible
// headings are not tooltips.
function collectControls(source: string): { untitled: Finding[]; literals: LiteralFinding[] } {
  const untitled: Finding[] = [];
  const literals: LiteralFinding[] = [];
  const root = parse(source, { modern: true }) as unknown as Node;
  const aliases = controlAliases(root);
  function visit(node: unknown, covered: boolean): boolean {
    if (Array.isArray(node)) return node.map((child) => visit(child, covered)).some(Boolean);
    if (!isNode(node)) return false;
    if (node.type !== 'RegularElement' && node.type !== 'Component') {
      return Object.entries(node).filter(([key]) => key !== 'attributes')
        .map(([, child]) => visit(child, covered)).some(Boolean);
    }
    const title = findAttr(node.attributes ?? [], ['title']);
    let verdict: TitleVerdict | null = null;
    let cleared = false;
    if (title) {
      if (isExplicitEmptyTitle(title)) cleared = true;
      else verdict = classifyTitle(title, source);
    }
    const now = cleared ? false : covered || (verdict?.covered ?? false);
    const own = isControl(node, source, aliases);
    const opaque = node.type === 'Component' && !CONTROL_COMPONENTS.has(node.name ?? '')
      && !aliases.has(node.name ?? '');
    const below = Object.entries(node).filter(([key]) => key !== 'attributes')
      .map(([, child]) => visit(child, opaque ? covered : now)).some(Boolean);
    if (opaque) return own || below;
    if (own && !now) {
      untitled.push({ key: controlKey(node, source), line: lineOf(source, node.start ?? 0) });
    }
    if (verdict && verdict.literals.length > 0 && (own || below)) {
      for (const literal of verdict.literals) {
        literals.push({ title: literal, line: lineOf(source, node.start ?? 0) });
      }
    }
    return own || below;
  }
  visit(root.fragment, false);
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
// control must be listed with its exact count and every entry must still
// match a control with that same count. Failure messages name the file, line
// and key, and only ask for tooltips, translation routing or stale-entry
// cleanup: a count is fixed by editing the lists, never by raising it, and a
// new gap is never covered by adding a debt row.
function listFailures(
  path: string,
  actual: Map<string, { count: number; lines: number[] }>,
  expected: Record<string, { count: number; reason: string }>,
  heal: () => string,
): string[] {
  const failures: string[] = [];
  for (const [key, found] of actual) {
    const entry = expected[key];
    const where = `${path}:${found.lines.join(',')}`;
    if (!entry) {
      failures.push(`${where}: control ${key} has no tooltip and is in neither list. ${heal()}`);
    } else if (found.count > entry.count) {
      failures.push(`${where}: control ${key} appears ${found.count}x but`
        + ` the list allows ${entry.count}x. Give the new control a tooltip.`);
    } else if (found.count < entry.count) {
      failures.push(`${where}: control ${key} appears ${found.count}x but`
        + ` the list allows ${entry.count}x. Shrink the stale entry.`);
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
  const heal = () => 'Route the title through t()/moreText() or another translation helper.';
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
      const heal = () => 'Give it a tooltip.';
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
      '../../x.svelte', empty, { 'button x': { count: 1, reason: 'r' } }, () => 'heal');
    expect(stale).toEqual([
      '../../x.svelte: list entry button x matches no control.'
      + ' Remove it so the lists cannot go stale.',
    ]);
  });

  it('reports a control that exceeds its listed count', () => {
    const actual = new Map([['button x', { count: 2, lines: [3, 9] }]]);
    const failures = listFailures(
      '../../x.svelte', actual, { 'button x': { count: 1, reason: 'r' } }, () => 'heal');
    expect(failures).toEqual([
      '../../x.svelte:3,9: control button x appears 2x but the list allows 1x.'
      + ' Give the new control a tooltip.',
    ]);
  });

  it('reports a reason-helper-only title (FilterInstrumentHost)', () => {
    const source = '<button title={disabledFieldReasonText(filterPassband.filterShape)}'
      + ' onclick={select}>NAR</button>';
    expect(collectControls(source).untitled.map((finding) => finding.key)).toEqual(['button NAR']);
  });

  it('reports a shortcut-helper-only title (FilterInstrumentHost)', () => {
    const source = '<button title={disabledFieldReasonText(modeFilter.currentMode)'
      + ' ?? modeShortcut(choice) ?? undefined} onclick={select}>CW</button>';
    expect(collectControls(source).untitled.map((finding) => finding.key)).toEqual(['button CW']);
  });

  it('reports a nested reason access (VfoOperationGroup)', () => {
    const source = '<HardwareButton title={projection.swap.availability.reason}'
      + ' onclick={swap}>SWAP</HardwareButton>';
    expect(collectControls(source).untitled.map((finding) => finding.key))
      .toEqual(['HardwareButton SWAP']);
  });

  it('lets a shortcut with a descriptive fallback count', () => {
    const source = '<button title={modeShortcut(choice) ?? label} onclick={select}>CW</button>';
    expect(collectControls(source)).toEqual({ untitled: [], literals: [] });
  });

  it('records literal words inside mixed attribute text', () => {
    const { untitled, literals } = collectControls(
      '<button title="Scope mode: {label}" onclick={select}>{label}</button>');
    expect(untitled).toEqual([]);
    expect(literals).toEqual([{ title: 'Scope mode:', line: 1 }]);
  });

  it('records literal words inside a computed template (DspInstrumentHost)', () => {
    const source = '<button title={disabledFieldReasonText(current)'
      + ' ?? `${label} — click to toggle; hold for settings`} onclick={toggle}>{label}</button>';
    const { untitled, literals } = collectControls(source);
    expect(untitled).toEqual([]);
    expect(literals).toEqual([{ title: '— click to toggle; hold for settings', line: 1 }]);
  });

  it('records a literal result branch (CwPanel)', () => {
    const source = '<HardwareButton title={twinPeak ? null'
      + " : 'Twin Peak Filter only works in RTTY/RTTY-R'} onclick={toggle}>TPF</HardwareButton>";
    const { untitled, literals } = collectControls(source);
    expect(untitled).toEqual([]);
    expect(literals).toEqual([
      { title: 'Twin Peak Filter only works in RTTY/RTTY-R', line: 1 },
    ]);
  });

  it('ignores a template of only translated expressions and punctuation', () => {
    const source = '<button title={`${moreText(\'step.hint\')} ${moreText(\'step.cycle\')}`}'
      + ' onclick={cycle}>STEP</button>';
    expect(collectControls(source)).toEqual({ untitled: [], literals: [] });
  });

  it('reports an untitled focusable separator with handlers (SpectrumPanel)', () => {
    const source = '<div role="separator" tabindex="0" aria-label="Resize spectrum and waterfall"'
      + ' onpointerdown={start} onkeydown={keys}></div>';
    const { untitled } = collectControls(source);
    expect(untitled).toEqual([
      { key: 'div aria-label="Resize spectrum and waterfall"', line: 1 },
    ]);
  });

  it('reports an untitled action link (TxPanel)', () => {
    const source = '<a href="#settings-tx-audio"'
      + ' onclick={open}>{t(\'core.settings.txAudio.openLink\')}</a>';
    const { untitled, literals } = collectControls(source);
    expect(untitled.map((finding) => finding.key))
      .toEqual(['a {t(\'core.settings.txAudio.openLink\')}']);
    expect(literals).toEqual([]);
  });

  it('resolves a shared control imported under another name', () => {
    const source = '<script>import { HardwareButton as HB } from "../Button/HardwareButton.svelte";'
      + '</script><HB onclick={select}>ON</HB>';
    expect(collectControls(source).untitled.map((finding) => finding.key)).toEqual(['HB ON']);
  });

  it('lets an explicit empty title remove the inherited coverage', () => {
    const source = '<div title={t("core.tx.hold")}><button title="" onclick={key}>TX</button></div>';
    expect(collectControls(source).untitled.map((finding) => finding.key)).toEqual(['button TX']);
  });

  it('ignores an attribute spread as a title', () => {
    const source = '<button {...props} onclick={key}>TX</button>';
    expect(collectControls(source).untitled.map((finding) => finding.key)).toEqual(['button TX']);
  });

  it('reports a list entry with a higher count than found', () => {
    const actual = new Map([['button x', { count: 1, lines: [3] }]]);
    const failures = listFailures(
      '../../x.svelte', actual, { 'button x': { count: 2, reason: 'r' } }, () => 'heal');
    expect(failures).toEqual([
      '../../x.svelte:3: control button x appears 1x but the list allows 2x.'
      + ' Shrink the stale entry.',
    ]);
  });

  it('reports a new gap even when the list count was raised elsewhere', () => {
    const actual = new Map([
      ['button x', { count: 1, lines: [3] }],
      ['button y', { count: 1, lines: [9] }],
    ]);
    const failures = listFailures(
      '../../x.svelte', actual, { 'button x': { count: 2, reason: 'r' } }, () => 'heal');
    expect(failures).toEqual([
      '../../x.svelte:3: control button x appears 1x but the list allows 2x.'
      + ' Shrink the stale entry.',
      '../../x.svelte:9: control button y has no tooltip and is in neither list. heal',
    ]);
  });

  it('keeps source keys portable on Windows', () => {
    expect(toSourceKey(resolve(testDirectory, 'a\\b.svelte'))).toBe('../../lib/__tests__/a/b.svelte');
  });
});

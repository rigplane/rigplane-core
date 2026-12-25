import { ESLint } from 'eslint';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { resolveModuleForPath } from '../../scripts/control-feedback-ownership-eslint-plugin.mjs';

const ROOT = path.resolve(fileURLToPath(import.meta.url), '../../..');
const RULE = 'control-feedback-ownership/normalized-import-boundary';
const FILES = [
  'src/primitives/control-feedback/Probe.ts',
  'src/semantic/controls/Probe.ts',
] as const;
const FS_RUNTIME = `/@fs/${path.resolve(ROOT, 'src/lib/runtime/frontend-runtime')}`;
const FS_SINGLE_RUNTIME = FS_RUNTIME.replace('/@fs//', '/@fs/');

// One shared linter: constructing ESLint per lintText call re-reads the flat
// config and plugin graph every time, which took the rejection test past the
// default vitest timeout on a loaded runner (MOR-4214).
const eslint = new ESLint({ cwd: ROOT });

async function messages(code: string, filePath: string): Promise<readonly string[]> {
  const [result] = await eslint.lintText(code, { filePath });
  return result.messages.map((message) => message.ruleId ?? '<parser>');
}

// Warm the shared flat-config/plugin graph once outside the measured cases so
// the first scheduled unit does not pay config load plus parsing (MOR-5276).
// The load is setup, not the thing under test, so it runs at module scope like
// an import: a hook would put a time limit on it, and on a starved CI runner the
// load alone passed that limit (MOR-5297).
await messages(`import type { ServerState } from '$lib/types/state';`, FILES[0]);

const FORBIDDEN = [
  [`import value from '$lib/runtime/tx-controller/managed-controller';`, 'static import'],
  [`import value from '$lib//runtime/frontend-runtime';`, 'repeated-separator import'],
  [`export { value } from '$lib//runtime/frontend-runtime';`, 'repeated-separator named export'],
  [`export * from '$lib//runtime/frontend-runtime';`, 'repeated-separator export star'],
  [`void import('$lib//runtime/frontend-runtime');`, 'repeated-separator dynamic import'],
  ['void import(`$lib//runtime/frontend-runtime`);', 'repeated-separator template import'],
  [`import value from '/src/lib/runtime/frontend-runtime';`, 'Vite-root import'],
  [`export { value } from '/src/lib/runtime/frontend-runtime';`, 'Vite-root named export'],
  [`export * from '/src/lib/runtime/frontend-runtime';`, 'Vite-root export star'],
  [`void import('/src/lib/runtime/frontend-runtime');`, 'Vite-root dynamic import'],
  ['void import(`/src/lib/runtime/frontend-runtime`);', 'Vite-root template dynamic import'],
  [`import value from '${FS_RUNTIME}?raw#module';`, 'Vite FS import'],
  [`export { value } from '${FS_RUNTIME.replace('/@fs//', '/@fs////')}#module';`, 'Vite FS named export'],
  [`export * from '${FS_RUNTIME}?worker';`, 'Vite FS export star'],
  [`void import('${FS_RUNTIME.replace('/@fs//', '/@fs///')}?raw#module');`, 'Vite FS dynamic import'],
  [`void import(\`${FS_RUNTIME}?url#module\`);`, 'Vite FS template import'],
  [`import value from '${FS_SINGLE_RUNTIME}';`, 'single-slash Vite FS import'],
  [`export { value } from '${FS_SINGLE_RUNTIME.replace('/src/lib/', '/src/lib/./')}#module';`, 'single-slash Vite FS named export'],
  [`export * from '${FS_SINGLE_RUNTIME.replace('/src/lib/', '/src//lib/')}?worker';`, 'single-slash Vite FS export star'],
  [`void import('${FS_SINGLE_RUNTIME}?raw#module');`, 'single-slash Vite FS dynamic import'],
  [`void import(\`${FS_SINGLE_RUNTIME.replace('/src/lib/', '/src/./lib/')}?url#module\`);`, 'single-slash Vite FS template import'],
  [`import value from '${path.resolve(ROOT, 'src/lib/runtime/frontend-runtime')}';`, 'filesystem absolute import'],
  [`import type { ControlFeedback } from '$lib/types/../runtime/adapters/panel-adapters';`, 'type import alias traversal'],
  [`export { runtime } from '$lib/runtime/frontend-runtime';`, 'named export'],
  [`export * from '$lib/runtime/commands/radio-intents';`, 'export star'],
  [`void import('$lib/runtime/tx-controller/managed-controller');`, 'literal dynamic import'],
  ['void import(`$lib/runtime/frontend-runtime`);', 'literal template dynamic import'],
  [`void import(\`$lib/runtime/${'${owner}'}\`);`, 'template dynamic import'],
  [`void import(owner);`, 'non-literal dynamic import'],
  [`import value from '../../lib/runtime/tx-controller/managed-controller';`, 'relative traversal'],
] as const;

describe('normalized ControlFeedback ownership boundary (MOR-1712)', () => {
  it('normalizes Vite mixed Windows separators before ownership resolution', () => {
    const win = path.win32;
    const filename = 'C:\\workspace\\frontend\\src\\primitives\\control-feedback\\Probe.ts';
    const root = 'C:\\workspace\\frontend';

    expect(resolveModuleForPath('$lib/\\runtime\\frontend-runtime', filename, root, win))
      .toBe(win.resolve(root, 'src/lib/runtime/frontend-runtime'));
    expect(resolveModuleForPath('/src\\lib\\runtime\\frontend-runtime', filename, root, win))
      .toBe(win.resolve(root, 'src/lib/runtime/frontend-runtime'));
    expect(resolveModuleForPath('$lib/\\types\\state', filename, root, win))
      .toBe(win.resolve(root, 'src/lib/types/state'));
    expect(resolveModuleForPath('/src\\lib\\types\\state', filename, root, win))
      .toBe(win.resolve(root, 'src/lib/types/state'));
  });

  const ALLOWED = [
    `import type { ServerState } from '$lib/types/state';`,
    `export type { ServerState } from '$lib/types/../types/state';`,
    `import type { ServerState } from '$lib/runtime/../types/state';`,
    `import type { ServerState } from '$lib//runtime/../types/state';`,
    `import type { ServerState } from '$lib///types/state';`,
    `import type { ServerState } from '/src/lib/runtime/../types/state';`,
    `import type { ServerState } from '/src//lib/runtime/../types/state';`,
    `import type { ServerState } from '/@fs/${path.resolve(ROOT, 'src/lib/types/state')}?raw#module';`,
    `import type { ServerState } from '/@fs/${path.resolve(ROOT, 'src/lib/./runtime/../types/state').slice(1)}?raw#module';`,
    `import type { ServerState } from '../../lib/runtime/../types/state';`,
    `import type { Snippet } from 'svelte';`,
    `import type { Presentation } from '../../primitives/control-feedback/control-feedback-presentation';`,
    `void import('$lib/types/state');`,
    'void import(`$lib/types/state`);',
  ] as const;

  // One scheduled unit per (file, form): bounds lint work to a single lintText
  // call each instead of serially linting the whole matrix in one timed case.
  const REJECTION_CASES = FILES.flatMap((filePath) =>
    FORBIDDEN.map(([code, label]) => ({ filePath, code, label })),
  );
  const ACCEPTANCE_CASES = FILES.flatMap((filePath) =>
    ALLOWED.map((code) => ({ filePath, code })),
  );

  it.each(REJECTION_CASES)('rejects $label from $filePath', async ({ filePath, code, label }) => {
    expect(await messages(code, filePath), label).toContain(RULE);
  });

  it.each(ACCEPTANCE_CASES)('preserves $code from $filePath', async ({ filePath, code }) => {
    expect(await messages(code, filePath)).not.toContain(RULE);
  });

  it.each([
    'src/primitives/control-feedback/Probe.svelte',
    'src/semantic/controls/Probe.svelte',
  ])('enforces the same boundary in Svelte module scripts from %s', async (filePath) => {
    expect(await messages(`<script>import x from '$lib/runtime/frontend-runtime';</script>`, filePath))
      .toContain(RULE);
    expect(await messages(`<script>import type { ServerState } from '$lib/types/state';</script>`, filePath))
      .not.toContain(RULE);
  });
});

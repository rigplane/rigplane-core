/**
 * MOR-5212 — the suite starts only once every fixture entry has rendered once.
 *
 * Playwright takes `webServer.url` (the fixture HTML) as "server ready", but
 * vite answers that before it has transformed one module of the page's graph.
 * The suite's first test then paid the whole cold compile inside its own
 * `timeout`: on CI run 44781580755 (attempt 1, a slow runner) test 1 of
 * `capture-settle.spec.ts` spent its 30 s waiting for
 * `body[data-harness-ready]` and never saw it; the rerun of the same head
 * passed it in 7.5 s.
 *
 * Each fixture entry (`fixtures/*.html`) has its own script, so each entry is
 * loaded here once, before any test runs, until the render-complete marker the
 * specs themselves wait for. That is a real event, not a sleep. Once an entry
 * has rendered, vite holds its modules transformed, and the first test's own
 * load fetches them already compiled.
 *
 * Neither the navigation nor the wait carries an action timeout, on purpose.
 * A test's `timeout` is a budget for the test's own logic; the suite's one-time
 * compile is setup. Capping it at an action-sized 30 s would only move this
 * failure from test 1 to this file. The bound is the job's own limit
 * (`timeout-minutes` in `visual.yml`); Playwright sets no other limit on a
 * global setup. No test timeout changes. A page that throws before it is ready
 * fails this setup at once instead of waiting.
 */
import { readdirSync } from 'node:fs';
import path from 'node:path';
import { chromium, type FullConfig, type Page } from '@playwright/test';

const HERE = path.dirname(new URL(import.meta.url).pathname);
const FIXTURES = path.resolve(HERE, '../../../fixtures');
const READY = 'body[data-harness-ready="true"]';

/** The query an entry needs before it mounts at all (it throws without it). */
const REQUIRED_QUERY: Readonly<Record<string, string>> = {
  'skin-witness.html': '?skin=desktop-v2&fixture=topology-2-main-sub',
};

async function loadUntilReady(page: Page, url: string): Promise<void> {
  let onError: (error: Error) => void = () => {};
  const pageError = new Promise<never>((_, reject) => { onError = reject; });
  page.on('pageerror', onError);
  try {
    // `commit`: the HTML is served before any module is transformed, so the
    // navigation itself is not where the compile is waited for. `timeout: 0`:
    // `goto` would otherwise carry Playwright's default 30 s navigation
    // timeout, and a cold server slow enough to starve test 1 is slow enough
    // to starve this navigation too.
    await page.goto(url, { waitUntil: 'commit', timeout: 0 });
    await Promise.race([page.waitForSelector(READY, { timeout: 0 }), pageError]);
  } finally {
    page.off('pageerror', onError);
  }
}

export default async function globalSetup(config: FullConfig): Promise<void> {
  const use = config.projects[0]?.use;
  if (!use?.baseURL) throw new Error('MOR-5212 warm-up: the visual config sets no baseURL');
  // Same launch options as the specs (`use.launchOptions`): the witness pages
  // render through the same SwiftShader WebGL the baselines do.
  const browser = await chromium.launch(use.launchOptions);
  try {
    const page = await browser.newPage();
    for (const entry of readdirSync(FIXTURES).filter((name) => name.endsWith('.html')).sort()) {
      await loadUntilReady(page, `${use.baseURL}/fixtures/${entry}${REQUIRED_QUERY[entry] ?? ''}`);
    }
  } finally {
    await browser.close();
  }
}

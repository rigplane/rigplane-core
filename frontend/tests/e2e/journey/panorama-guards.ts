import { expect, type Page } from '@playwright/test';

/**
 * MOR-4392: one error watch for every panorama spec. A Svelte
 * "effect_update_depth_exceeded" or an uncaught page error kills reactive
 * updates silently (the owner's dead MORE button recovered only by a
 * reload), so every panorama spec asserts their absence at the end.
 */
export interface PanoramaErrorWatch {
  readonly pageErrors: string[];
  readonly consoleErrors: string[];
}

export function watchPanoramaErrors(page: Page): PanoramaErrorWatch {
  const watch: PanoramaErrorWatch = { pageErrors: [], consoleErrors: [] };
  page.on('pageerror', (error) => watch.pageErrors.push(error.message));
  page.on('console', (message) => {
    if (message.type() === 'error') watch.consoleErrors.push(message.text());
  });
  return watch;
}

/** Every panorama spec: zero page errors and no Svelte effect-depth loop. */
export function expectPanoramaSettled(watch: PanoramaErrorWatch): void {
  expect(watch.pageErrors, 'page errors').toEqual([]);
  expect(
    watch.consoleErrors.filter((text) => text.includes('effect_update_depth_exceeded')),
    'effect_update_depth_exceeded',
  ).toEqual([]);
}

/** Interactive churn specs additionally demand a clean console. Resource
 * load failures (HTTP-level, e.g. a harness endpoint answering 502) are
 * server behaviour, not a page error — the JS-error watch stays strict. */
export function expectPanoramaClean(watch: PanoramaErrorWatch): void {
  expectPanoramaSettled(watch);
  expect(
    watch.consoleErrors.filter((text) => !text.startsWith('Failed to load resource')),
    'console errors',
  ).toEqual([]);
}

/**
 * A control session that lapses in the middle of a row (a page or host frozen
 * past the 6 s controller lease) loses the input made while the page
 * reconnects: commands are never replayed into a new session. The frequency is
 * then short, and a bare frequency assertion would blame tuning. This reports
 * the lost session instead. It changes only the failure text: a row whose
 * frequency is right still passes.
 */
export function watchRadioFrequency(
  page: Page,
  port: number,
): (expectedHz: number, timeoutMs?: number) => Promise<void> {
  let drops = 0;
  page.on('websocket', (socket) => {
    if (new URL(socket.url()).pathname === '/api/v1/ws') socket.on('close', () => { drops += 1; });
  });
  return async (expectedHz, timeoutMs = 10_000) => {
    await expect.poll(async () => {
      const response = await page.request.get(`http://127.0.0.1:${port}/api/v1/state`);
      const hz = ((await response.json()) as { main?: { freqHz?: number } }).main?.freqHz;
      return hz !== expectedHz && drops > 0
        ? `control session lost: /api/v1/ws closed ${drops}x mid-row, radio left at ${hz}`
        : hz;
    }, { timeout: timeoutMs }).toBe(expectedHz);
  };
}

import { test, expect, type Page, type Locator } from '@playwright/test';
import bandPlanGoldens from '../../../src/components/spectrum/__tests__/fixtures/band-plan-responses.json' with { type: 'json' };

test.use({ actionTimeout: 10_000 });

// MOR-6616: capture navigation intent and context loss even when Playwright
// has no second committed navigation to report.
const pageEvents: string[] = [];

test.beforeEach(async ({ page }) => {
  pageEvents.length = 0;
  const start = Date.now();
  const note = (line: string) => pageEvents.push(`+${Date.now() - start}ms ${line.slice(0, 300)}`);
  page.on('framenavigated', (frame) => {
    if (frame === page.mainFrame()) note(`navigated ${frame.url()}`);
  });
  page.on('console', (message) => note(`console ${message.type()}: ${message.text()}`));
  page.on('pageerror', (error) => note(`page error: ${error.stack ?? error.message}`));
  page.on('crash', () => note('page crashed'));
  page.on('requestfailed', (request) => note(`request failed ${request.url()}: ${request.failure()?.errorText}`));
  page.on('response', (response) => {
    if (response.status() >= 400 && response.request().resourceType() === 'script') {
      note(`script response ${response.status()} ${response.url()}`);
    }
  });
  page.on('websocket', (socket) => {
    socket.on('framereceived', ({ payload }) => note(`ws ${socket.url()} ${String(payload)}`));
    socket.on('close', () => note(`ws closed ${socket.url()}`));
  });
  await page.addInitScript(() => {
    window.addEventListener('vite:preloadError', (event) => {
      console.debug('vite:preloadError', 'payload' in event ? String(event.payload) : '');
    });
  });
  const cdp = await page.context().newCDPSession(page);
  cdp.on('Page.frameRequestedNavigation', ({ reason, url }) => note(`navigation requested (${reason}) ${url}`));
  cdp.on('Page.frameStartedNavigating', ({ navigationType, url }) => note(`navigation started (${navigationType}) ${url}`));
  cdp.on('Runtime.executionContextDestroyed', ({ executionContextId }) => note(`execution context ${executionContextId} destroyed`));
  cdp.on('Runtime.executionContextsCleared', () => note('execution contexts cleared'));
  await Promise.all([cdp.send('Page.enable'), cdp.send('Runtime.enable')]);
});

test.afterEach(({}, testInfo) => {
  if (testInfo.status !== testInfo.expectedStatus) {
    console.log(`page events of the failed row:\n${pageEvents.join('\n')}`);
  }
});

async function open(page: Page, path: string, inset: number) {
  await page.goto(path);
  await page.waitForSelector('body[data-harness-ready="true"]');
  await page.evaluate(async (value) => {
    document.documentElement.style.setProperty('--rp-chrome-top', `${value}px`);
    const harnessPath = '/fixtures/harness-state.ts';
    const radioPath = '/src/lib/stores/radio.svelte.ts';
    const { harness } = await import(harnessPath);
    if (!harness.state) return;
    const { setRadioState } = await import(radioPath);
    const unobserved = {
      dataMode: null, sMeter: null, att: null, preamp: null,
      nb: null, nr: null, afLevel: null, rfGain: null, squelch: null,
    };
    if (!setRadioState({
      ...harness.state,
      revision: 1, stateRevision: 1, freshnessRevision: 1, observationSeq: 1,
      updatedAt: '2026-10-28T00:00:00Z', tunerStatus: null,
      connection: { rigConnected: true, radioReady: true, controlConnected: true },
      main: { ...unobserved, ...harness.state.main },
      sub: { ...unobserved, ...harness.state.sub },
    })) throw new Error('Geometry fixture radio state was rejected');
  }, inset);
}

async function fits(locator: Locator, top: number, bottom: number) {
  const box = await locator.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.height).toBeGreaterThan(0);
  expect(box!.y).toBeGreaterThanOrEqual(top - 1);
  expect(box!.y + box!.height).toBeLessThanOrEqual(bottom + 1);
}

test('desktop defaults to the full viewport without a shell inset', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 812 });
  await page.goto('/fixtures/skin-witness.html?skin=desktop-v2');
  await page.waitForSelector('body[data-harness-ready="true"]');
  const box = await page.locator('.radio-layout').boundingBox();
  expect(box!.y).toBe(0);
  expect(box!.y + box!.height).toBe(812);
});

for (const inset of [0, 48]) {
  for (const surface of [
    { name: 'bottom sheet', path: 'components-v2/controls/BottomSheet', props: { open: true, title: 'Geometry' }, selectors: ['.m-sheet-backdrop', '.m-sheet'] },
    { name: 'report', path: 'components-v2/dialogs/SendReportDialog', props: { open: true }, selectors: ['.modal-backdrop', '.modal'] },
    { name: 'frequency entry', path: 'semantic/FrequencyEntryDialog', props: { open: true, targetLabel: 'MAIN' }, selectors: ['.frequency-entry-backdrop', '.frequency-entry-dialog'] },
    { name: 'EiBi', path: 'components/spectrum/EiBiBrowser', props: { visible: true }, selectors: ['.eibi-backdrop', '.eibi-modal'] },
    { name: 'attenuator', path: 'components-v2/controls/AttenuatorControl', props: { values: [0, 6, 12, 18, 24, 30], selected: 0 }, trigger: 'More attenuator values', selectors: ['.menu-backdrop', '.menu'] },
    { name: 'timeout', path: 'components-v2/controls/ManagedTotStatusControl', props: {}, trigger: 'TOT OFF', selectors: ['.managed-tot-popover-backdrop', '.managed-tot-popover'] },
    { name: 'scope settings', path: 'components/spectrum/ScopeSettingsPopover', props: {}, selectors: ['.popover-backdrop', '.scope-settings-popover'] },
    { name: 'TX levels', path: 'components-v2/panels/TxPanel', props: {}, trigger: '⚙ LEVELS', selectors: ['.modal-backdrop', '.tx-modal'] },
    { name: 'band details', path: 'components/spectrum/BandPlanOverlay', props: { startFreq: 14000000, endFreq: 14350000 }, click: '.band-segment', selectors: ['.popup-backdrop', '.segment-popup', '.popup-close'] },
    { name: 'band details (Enter)', path: 'components/spectrum/BandPlanOverlay', props: { startFreq: 14000000, endFreq: 14350000 }, press: ['.band-segment', 'Enter'], selectors: ['.popup-backdrop', '.segment-popup', '.popup-close'] },
    { name: 'band details (Space)', path: 'components/spectrum/BandPlanOverlay', props: { startFreq: 14000000, endFreq: 14350000 }, press: ['.band-segment', 'Space'], selectors: ['.popup-backdrop', '.segment-popup', '.popup-close'] },
  ]) {
    test(`${surface.name} surfaces fit both edges with ${inset}px chrome`, async ({ page }) => {
      await open(page, '/fixtures/skin-witness.html?skin=desktop-v2', inset);
      await page.evaluate(async ({ path, props }) => {
        const sveltePath = '/node_modules/.vite/deps/svelte.js';
        const componentPath = `/src/${path}.svelte`;
        const { mount, createRawSnippet } = await import(sveltePath);
        const { default: Component } = await import(componentPath);
        const target = document.createElement('div');
        target.style.cssText = 'position:fixed;top:150px;left:20px;width:700px;height:40px;z-index:9999';
        document.body.append(target);
        mount(Component, { target, props: {
          ...props, onClose: () => {}, onchange: () => {},
          children: createRawSnippet(() => ({ render: () => '<div>Geometry content</div>' })),
        } });
      }, surface);
      if (surface.trigger) await page.getByRole('button', { name: surface.trigger, exact: true }).last().click();
      if (surface.click) await page.locator(surface.click).first().click();
      if (surface.press) {
        const [target, key] = surface.press;
        await page.locator(target).first().focus();
        await page.keyboard.press(key);
      }
      for (const selector of surface.selectors) {
        const node = page.locator(selector).last();
        await expect(node).toBeVisible();
        await fits(node, inset, 800);
      }
    });
  }

  for (const control of [
    { name: 'layer list', selector: '.layer-toggle-btn', backdrop: '.layer-dropdown-backdrop', panel: '.layer-dropdown' },
  ]) {
    test(`${control.name} surfaces clear ${inset}px chrome`, async ({ page }) => {
      await page.route('**/api/v1/band-plan/layers', (route) => route.fulfill({ json: bandPlanGoldens.layers }));
      await page.route('**/api/v1/band-plan/config', (route) => route.fulfill({ json: bandPlanGoldens.config.US }));
      await open(page, '/fixtures/spectrum-witness.html', inset);
      await page.locator(control.selector).click();
      await fits(page.locator(control.backdrop), inset, 800);
      await fits(page.locator(control.panel), inset, 800);
    });
  }

  test(`global TX, fault, power and toast surfaces clear ${inset}px chrome`, async ({ page }) => {
    await open(page, '/fixtures/skin-witness.html?skin=desktop-v2', inset);
    await page.evaluate(async () => {
      const sveltePath = '/node_modules/.vite/deps/svelte.js';
      const hostPath = '/src/AppGlobalHost.svelte';
      const harnessPath = '/fixtures/harness-state.ts';
      const runtimePath = '/fixtures/stubs/runtime.ts';
      const wsPath = '/src/lib/transport/ws-client.ts';
      const { mount } = await import(sveltePath);
      const { default: Host } = await import(hostPath);
      const { harness } = await import(harnessPath);
      const { runtime } = await import(runtimePath);
      Object.defineProperty(runtime, 'radioPowerOn', { get: () => false });
      harness.tx = { ...harness.tx, radioTx: 'on', fault: 'Geometry fault' };
      mount(Host, { target: document.body });
      const { emitLocalNotification } = await import(wsPath);
      emitLocalNotification('error', 'Geometry toast', 'geometry');
    });
    for (const selector of ['.global-tx', '.global-tx-fault', '.power-off-overlay', '.toast-container']) {
      await expect(page.locator(selector)).toBeVisible();
      await fits(page.locator(selector), inset, 800);
    }
  });

  test(`App bootstrap error fits both edges with ${inset}px chrome`, async ({ page }) => {
    // Extend the existing read-only TX fixture facade for App's root lifecycle.
    await page.route('**/fixtures/stubs/app-host.ts', async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, body: `${await response.text()}\nexport function provideManagedAppTxHost() { return { refreshAuthority() {}, dispose() {} }; }` });
    });
    await open(page, '/fixtures/spectrum-witness.html', inset);
    // MOR-6616: do not await App's import graph inside an evaluate. Chromium can
    // drop the promise such a long evaluate waits on ("Promise was collected" on
    // the protocol), which Playwright reports as "Execution context was
    // destroyed" although nothing navigated. The mount is only started here and
    // the overlay assertion below waits for it.
    await page.evaluate(() => { void (async () => {
      const sveltePath = '/node_modules/.vite/deps/svelte.js';
      const runtimePath = '/src/lib/runtime/frontend-runtime.ts';
      const appPath = '/src/App.svelte';
      const { mount } = await import(sveltePath);
      const { runtime } = await import(runtimePath);
      runtime.bootstrap = async () => { throw new Error('Geometry bootstrap failure'); };
      const { default: App } = await import(appPath);
      // The hosted lifecycle leaves the intentionally failed App mounted
      // while Playwright measures the overlay.
      mount(App, { target: document.body, props: { onRemoteTeardown: () => {} } });
    })(); });
    const overlay = page.locator('.error-overlay').filter({ hasText: 'Geometry bootstrap failure' });
    // The wait for the mount keeps the bound it had inside the evaluate: the test's.
    await expect(overlay).toBeVisible({ timeout: 0 });
    await fits(overlay, inset, 800);
  });

  test(`desktop settings and keyboard leader clear ${inset}px chrome`, async ({ page }) => {
    await open(page, '/fixtures/skin-witness.html?skin=desktop-v2', inset);
    await page.evaluate(async () => {
      const sveltePath = '/node_modules/.vite/deps/svelte.js';
      const keyboardPath = '/src/components-v2/layout/KeyboardHandler.svelte';
      const { mount } = await import(sveltePath);
      const { default: KeyboardHandler } = await import(keyboardPath);
      mount(KeyboardHandler, { target: document.body, props: { config: {
        leaderKey: 'z', leaderTimeoutMs: 10000, altHints: true, helpTitle: 'Geometry',
        bindings: [{ id: 'geometry', action: 'geometry', sequence: ['z', 'f'], section: 'Geometry' }],
      } } });
    });
    await page.keyboard.press('z');
    await expect(page.locator('.keyboard-leader-pill')).toBeVisible();
    await fits(page.locator('.keyboard-leader-pill'), inset, 800);
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: 'Radio Controls', exact: true }).click();
    // MOR-6325 rebuilt the desktop Settings dialog on the shared UiDialog:
    // the backdrop and the dialog keep what this clears (the chrome inset).
    await fits(page.getByTestId('ui-dialog-backdrop'), inset, 800);
    await fits(page.getByTestId('settings-dialog'), inset, 800);
  });

  for (const landscape of [false, true]) {
    test(`mobile step picker backdrop fits with ${inset}px chrome, landscape ${landscape}`, async ({ page }) => {
      const height = landscape ? 375 : 812;
      await page.setViewportSize({ width: landscape ? 812 : 375, height });
      await open(page, '/fixtures/mobile-witness.html', inset);
      await page.locator(landscape ? '.m-ls-step-btn' : '.m-tune-step').click();
      await fits(page.locator('.m-step-picker-backdrop'), inset, height);
    });
  }

  test(`now-playing surfaces clear ${inset}px chrome`, async ({ page }) => {
    await open(page, '/fixtures/skin-witness.html?skin=desktop-v2', inset);
    await page.evaluate(async () => {
      const sveltePath = '/node_modules/.vite/deps/svelte.js';
      const statusPath = '/src/components-v2/layout/StatusBar.svelte';
      const runtimePath = '/fixtures/stubs/runtime.ts';
      const { mount } = await import(sveltePath);
      const { runtime } = await import(runtimePath);
      runtime.system = { identifyFrequency: async () => ({ stations: [{
        station: 'Geometry station', freq_khz: 14250, language_name: 'English',
        country: 'US', target: 'World', time_str: 'local', on_air: true,
      }] }) };
      const { default: StatusBar } = await import(statusPath);
      mount(StatusBar, { target: document.body });
    });
    await page.locator('.now-playing').last().click();
    await fits(page.locator('.np-backdrop'), inset, 800);
    await fits(page.locator('.np-detail'), inset, 800);
  });

  test(`mobile spectrum display settings clear ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 600, height: 800 });
    await open(page, '/fixtures/spectrum-witness.html', inset);
    await page.getByRole('button', { name: 'Display settings', exact: true }).click();
    await fits(page.locator('.popover-backdrop'), inset, 800);
    await fits(page.locator('.display-gear-popover'), inset, 800);
  });

  for (const layout of [
    { name: 'desktop', path: '/fixtures/skin-witness.html?skin=desktop-v2', selector: '.radio-layout', width: 1280 },
    { name: 'lcd', path: '/fixtures/skin-witness.html?skin=lcd-cockpit', selector: '.lcd-layout', width: 1280 },
    { name: 'portrait', path: '/fixtures/mobile-witness.html', selector: '.m-layout', width: 375 },
  ]) {
    test(`${layout.name} fits both viewport edges with ${inset}px chrome`, async ({ page }) => {
      await page.setViewportSize({ width: layout.width, height: 812 });
      await open(page, layout.path, inset);
      await fits(page.locator(layout.selector), inset, 812);
      const box = await page.locator(layout.selector).boundingBox();
      expect(box!.y).toBeCloseTo(inset, 0);
      expect(box!.y + box!.height).toBeCloseTo(812, 0);
    });
  }

  test(`landscape phone fits both viewport edges with ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 812, height: 375 });
    await open(page, '/fixtures/mobile-witness.html', inset);
    const layout = page.locator('.m-landscape');
    await fits(layout, inset, 375);
    const box = await layout.boundingBox();
    expect(box!.y).toBeCloseTo(inset, 0);
    expect(box!.y + box!.height).toBeCloseTo(375, 0);
  });

  test(`confirmation backdrop clears ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 800, height: 500 });
    await open(page, '/fixtures/spectrum-witness.html', inset);
    await page.evaluate(async () => {
      const sveltePath = '/node_modules/.vite/deps/svelte.js';
      const componentPath = '/src/components-v2/dialogs/ConfirmDialog.svelte';
      const { mount } = await import(sveltePath);
      const { default: ConfirmDialog } = await import(componentPath);
      mount(ConfirmDialog, { target: document.body, props: {
        open: true, message: 'Confirm geometry', confirmLabel: 'Confirm', cancelLabel: 'Cancel',
        onConfirm: () => {}, onCancel: () => {},
      } });
    });
    await fits(page.locator('.modal-backdrop'), inset, 500);
    const box = await page.locator('.modal-backdrop').boundingBox();
    expect(box!.y).toBeCloseTo(inset, 0);
    expect(box!.y + box!.height).toBeCloseTo(500, 0);
    await fits(page.getByRole('alertdialog'), inset, 500);
  });

  test(`fullscreen spectrum fits both viewport edges with ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await open(page, '/fixtures/spectrum-witness.html', inset);
    await page.getByTitle('Expand spectrum', { exact: true }).click();
    const panel = page.locator('.spectrum-panel.fullscreen');
    await fits(panel, inset, 800);
    const box = await panel.boundingBox();
    expect(box!.y).toBeCloseTo(inset, 0);
    expect(box!.y + box!.height).toBeCloseTo(800, 0);
  });

  test(`fullscreen spectrum inside the desktop shell fits both viewport edges with ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await open(page, '/fixtures/skin-witness.html?skin=desktop-v2', inset);
    await page.getByTitle('Expand spectrum', { exact: true }).first().click();
    const panel = page.locator('.spectrum-panel.fullscreen');
    await fits(panel, inset, 800);
    const box = await panel.boundingBox();
    expect(box!.y).toBeCloseTo(inset, 0);
    expect(box!.y + box!.height).toBeCloseTo(800, 0);
  });

  test(`landscape mobile fullscreen fits both viewport edges with ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 812, height: 375 });
    await open(page, '/fixtures/mobile-witness.html', inset);
    const fullscreen = page.getByTitle('Expand spectrum', { exact: true });
    await fullscreen.focus();
    await fullscreen.press('Enter');
    const panel = page.locator('.spectrum-panel.fullscreen');
    await fits(panel, inset, 375);
    const box = await panel.boundingBox();
    expect(box!.y).toBeCloseTo(inset, 0);
    expect(box!.y + box!.height).toBeCloseTo(375, 0);
  });

  test(`filter settings fit the remaining viewport with ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 260 });
    await open(page, '/fixtures/skin-witness.html?skin=desktop-v2', inset);
    await page.evaluate(async () => {
      const sveltePath = '/node_modules/.vite/deps/svelte.js';
      const panelPath = '/src/components-v2/panels/FilterPanel.svelte';
      const { mount } = await import(sveltePath);
      const { default: FilterPanel } = await import(panelPath);
      const target = document.createElement('div');
      target.style.cssText = 'position:fixed;top:100px;left:0;z-index:9999';
      document.body.append(target);
      mount(FilterPanel, { target });
    });
    await page.getByRole('button', { name: 'Open filter settings' }).click();
    const dialog = page.getByRole('dialog', { name: /Filter settings/ });
    await expect(dialog).toBeVisible();
    await fits(dialog, inset, 260);
    await fits(page.locator('.modal-backdrop'), inset, 260);
    expect(await dialog.evaluate((node) => {
      node.scrollTop = node.scrollHeight;
      return node.scrollTop;
    })).toBeGreaterThan(0);
    await fits(dialog.locator('.modal-actions'), inset, 260);
  });

  test(`keyboard help fits the remaining viewport with ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 260 });
    await open(page, '/fixtures/skin-witness.html?skin=desktop-v2', inset);
    await page.keyboard.press('?');
    const card = page.locator('.keyboard-help-card');
    await expect(card).toBeVisible();
    await fits(card, inset, 260);
    await fits(page.locator('.keyboard-help-overlay'), inset, 260);
    expect(await card.evaluate((node) => {
      node.scrollTop = node.scrollHeight;
      return node.scrollTop;
    })).toBeGreaterThan(0);
  });

  test(`two floating extensions stay reachable with ${inset}px chrome at 1280x500`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 500 });
    await page.route('**/api/local/v1/ui/manifest', (route) => route.fulfill({ json: {
      version: 1, host_api: '2.0', extensions: [
        { id: 'geometry-a', title: 'Geometry A', mount: 'floating-overlay', entry: '/geometry-a.js' },
        { id: 'geometry-b', title: 'Geometry B', mount: 'floating-overlay', entry: '/geometry-b.js' },
      ],
    } }));
    for (const id of ['geometry-a', 'geometry-b']) {
      await page.route(`**/${id}.js`, (route) => route.fulfill({
        contentType: 'text/javascript',
        body: `window.rigplaneExtensionHost.register({id:"${id}",render(node){const content=document.createElement("div");content.style.height="2000px";content.textContent="${id}";node.append(content);}});`,
      }));
    }
    await open(page, '/fixtures/spectrum-witness.html', inset);
    await page.evaluate(async () => {
      const meta = document.createElement('meta');
      meta.name = 'rigplane-local-supervisor';
      document.head.append(meta);
      localStorage.setItem('rigplane:local-extension-dock-layout:v1', JSON.stringify({
        version: 1, extensions: { 'geometry-a': { mode: 'floating' }, 'geometry-b': { mode: 'floating' } },
      }));
      const sveltePath = '/node_modules/.vite/deps/svelte.js';
      const hostPath = '/src/lib/local-extensions/LocalExtensionsHost.svelte';
      const { mount } = await import(sveltePath);
      const { default: Host } = await import(hostPath);
      mount(Host, { target: document.body });
    });
    const panels = page.locator('.local-extension-panel');
    await expect(panels).toHaveCount(2);
    await fits(panels.nth(0), inset + 12, 500 - 12);
    await fits(panels.nth(1), inset + 12, 500 - 12);
    // 1280px has room for both, so neither covers the other.
    const [first, second] = [await panels.nth(0).boundingBox(), await panels.nth(1).boundingBox()];
    expect(first!.x + first!.width).toBeLessThanOrEqual(second!.x);
  });

  for (const withBar of [false, true]) {
    test(`short scope More panel with ${inset}px chrome, bottom bar ${withBar}`, async ({ page }) => {
      await page.setViewportSize({ width: 800, height: 260 });
      await open(page, '/fixtures/spectrum-witness.html', inset);
      await page.evaluate(async (bar) => {
        const sveltePath = '/node_modules/.vite/deps/svelte.js';
        const componentPath = '/src/components/spectrum/ScopeMorePanel.svelte';
        const { mount, createRawSnippet } = await import(sveltePath);
        const { default: ScopeMorePanel } = await import(componentPath);
        const anchor = document.createElement('button');
        anchor.style.cssText = 'position:fixed;top:190px;right:20px;height:25px';
        document.body.append(anchor);
        if (bar) {
          const strip = document.createElement('div');
          strip.dataset.bottomBar = '';
          strip.style.cssText = 'position:fixed;bottom:0;height:40px;width:100%';
          document.body.append(strip);
        }
        mount(ScopeMorePanel, { target: document.body, props: {
          anchor, onClose: () => {},
          children: createRawSnippet(() => ({ render: () => '<div style="height:500px">Tall controls</div>' })),
        } });
      }, withBar);
      const panel = page.getByTestId('scope-more-panel');
      await expect(panel.getByText('Tall controls')).toBeAttached();
      await fits(panel, inset + 8, withBar ? 212 : 252);
      expect(await panel.evaluate((element) => element.scrollHeight)).toBeGreaterThan(
        await panel.evaluate((element) => element.clientHeight),
      );
      await fits(page.getByTestId('scope-more-backdrop'), inset, 260);
    });
  }

  test(`phone DSP dialog fits between ${inset}px chrome and tuning strip`, async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 500 });
    await open(page, '/fixtures/mobile-witness.html?fixture=topology-2-main-sub--phone', inset);
    await page.locator('[aria-controls="m-chip-panel-dsp"]').click();
    // The key in the panel row, not the option keys of the dialog it opens.
    const nr = page.locator('#m-chip-panel-dsp .dsp-btn-wrap').getByTitle(/^Reduces steady hiss using the radio itself\./);
    await nr.dispatchEvent('pointerdown');
    const dialog = page.getByRole('dialog', { name: 'Noise reduction settings', exact: true });
    await expect(dialog).toBeVisible();
    await nr.dispatchEvent('pointerup');
    const strip = await page.locator('.m-tuning-strip').boundingBox();
    await fits(dialog, inset + 8, strip!.y - 8);
    await fits(page.locator('.menu-backdrop'), inset, 500);
  });

  test(`flipped TX settings fit a short viewport with ${inset}px chrome`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 260 });
    await open(page, '/fixtures/skin-witness.html?skin=desktop-v2', inset);
    const trigger = page.getByRole('button', { name: 'VOX settings', exact: true });
    await trigger.evaluate((node) => {
      (node as HTMLElement).style.cssText = 'position:fixed;top:100px;right:20px';
    });
    await trigger.click();
    await fits(page.getByTestId('standard-tx-settings-popover'), inset + 8, 252);
  });

  for (const { mode, height, width } of [
    { mode: 'dock-left', height: 500, width: 1280 }, { mode: 'dock-right', height: 500, width: 1280 },
    { mode: 'collapsed', height: 500, width: 1280 },
    { mode: 'floating', height: 500, width: 1280 }, { mode: 'floating', height: 180, width: 1280 },
    { mode: 'floating', height: 180, width: 375 },
    { mode: 'dock-bottom', height: 180, width: 1280 },
    { mode: 'dock-bottom', height: 180, width: 375 },
  ]) {
    test(`${mode} fits below ${inset}px chrome at ${width}x${height}`, async ({ page }) => {
      await page.setViewportSize({ width, height });
      await page.route('**/api/local/v1/ui/manifest', (route) => route.fulfill({ json: {
        version: 1, host_api: '2.0', extensions: [
          { id: 'geometry', title: 'Geometry', mount: 'floating-overlay', entry: '/geometry-extension.js' },
        ],
      } }));
      await page.route('**/geometry-extension.js', (route) => route.fulfill({
        contentType: 'text/javascript',
        body: 'window.rigplaneExtensionHost.register({id:"geometry",render(node){const content=document.createElement("div");content.style.height="2000px";content.textContent="Geometry";node.append(content);}});',
      }));
      await open(page, '/fixtures/spectrum-witness.html', inset);
      await page.evaluate(async (dockMode) => {
        const meta = document.createElement('meta');
        meta.name = 'rigplane-local-supervisor';
        document.head.append(meta);
        localStorage.setItem('rigplane:local-extension-dock-layout:v1', JSON.stringify({
          version: 1, extensions: { geometry: { mode: dockMode } },
        }));
        const sveltePath = '/node_modules/.vite/deps/svelte.js';
        const hostPath = '/src/lib/local-extensions/LocalExtensionsHost.svelte';
        const { mount } = await import(sveltePath);
        const { default: Host } = await import(hostPath);
        mount(Host, { target: document.body });
      }, mode);
      // A collapsed panel is hidden; its pill is what stays on screen.
      const surface = page.locator(mode === 'collapsed' ? '.local-extension-pills' : '.local-extension-panel');
      await expect(surface).toBeVisible();
      const margin = width <= 760 ? 8 : 12;
      await fits(surface, inset + margin, height - margin);
    });
  }
}

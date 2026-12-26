import { test, expect, type Locator, type Page } from '@playwright/test';
import { writeFile } from 'node:fs/promises';
import { fixtureById } from '../../../fixtures/catalog';
import { fulfillControllerRoute, mockCapabilities, mockInfo, mockState } from './fixtures';
import type { Capabilities } from '../../../src/lib/types/capabilities';
import type { FieldStatusPublic, ServerState } from '../../../src/lib/types/state';

type TopologyId = 'topology-1-single' | 'topology-2-main-sub';

const METER_PATHS = ['main.sMeter', 'sub.sMeter', 'powerMeter', 'swrMeter',
  'alcMeter', 'compMeter', 'vdMeter', 'idMeter'] as const;
const unobservedMeters = (paths: readonly string[]) => Object.fromEntries(paths.map(path => [path, {
  storePath: path, observed: false, freshness: 'unknown' as const, availability: 'missing' as const,
}]));

function catalogFixture(id: TopologyId, known = true) {
  const fixture = fixtureById(id);
  if (!fixture) throw new Error(`Missing catalog fixture: ${id}`);
  const topologyState = fixture.state();
  const topologyCaps = fixture.caps();
  if (!topologyState || !topologyCaps) throw new Error(`Incomplete catalog fixture: ${id}`);
  const topologyRecord = topologyState as unknown as Record<string, unknown>;
  const state = {
    ...structuredClone(mockState),
    ...structuredClone(topologyState),
    main: {
      ...structuredClone(mockState.main),
      ...structuredClone(topologyState.main),
    },
  };
  if (Object.prototype.hasOwnProperty.call(topologyRecord, 'sub') && topologyState.sub) {
    state.sub = { ...structuredClone(mockState.sub), ...structuredClone(topologyState.sub) };
  } else {
    delete (state as unknown as { sub?: unknown }).sub;
  }
  if (!known) state.fieldStatus = unobservedMeters(METER_PATHS.filter(path =>
    Object.prototype.hasOwnProperty.call(topologyState.fieldStatus, path)));
  return {
    state,
    caps: { ...structuredClone(mockCapabilities), ...structuredClone(topologyCaps) },
  };
}

// Geometry-bearing values from the MOR-1413 IC-7300 observation (18f7e459).
// Keep provider/session metadata out of this portable fixture. Unknown cases
// retain raw values but withhold observation evidence, as the production smoke does.
function fixture(known: boolean) {
  const state = structuredClone(mockState);
  Object.assign(state, { powerLevel: 0, powerMeter: 0, swrMeter: 0, alcMeter: 0,
    compMeter: 0, vdMeter: 138, idMeter: 0, vfoSelect: 'A',
    sub: null,
    scopeControls: { receiver: 0, dual: false, mode: 0, span: 1, edge: 1,
      speed: 0, refDb: 0, hold: false, duringTx: true, centerType: 2,
      vbwNarrow: false, rbw: 0,
      fixedEdge: { rangeIndex: 1, edge: 1, startHz: 500000, endHz: 1500000 } } });
  Object.assign(state.main, { freqHz: 14035720, mode: 'CW', filter: 3, filterWidth: 150,
    sMeter: -54, afLevel: 0.2, rfGain: 0.6705882352941176, preamp: 2, nb: true,
    nrLevel: 72, nbLevel: 137, activeSlot: 'A',
    unselectedVfo: { freqHz: 14332000, mode: 'USB', filterNum: 1, dataMode: 0 } });
  state.updatedAt = new Date().toISOString();
  const fields: Record<string, unknown> = {};
  function observe(obj: object, prefix = '') {
    for (const [key, value] of Object.entries(obj)) {
      const path = prefix ? `${prefix}.${key}` : key;
      // Synthetic observation provenance for this fixture, not a radio measurement.
      fields[path] = { observed: true, freshness: 'fresh', availability: 'available', storePath: path, lastObservedMonotonic: 0 };
      if (value && typeof value === 'object') observe(value, path);
    }
  }
  if (known) observe(state);
  else Object.assign(fields, unobservedMeters(METER_PATHS.filter(path => path !== 'sub.sMeter')));
  // IC-7300 reports selected/unselected readback without proving A/B identity.
  delete fields['main.activeSlot'];
  delete fields.active;
  state.fieldStatus = fields as typeof state.fieldStatus;
  const caps: Capabilities = { ...structuredClone(mockCapabilities), model: 'IC-7300', receivers: 1,
    vfoScheme: 'ab', vfoReadback: 'selected_unselected',
    audioFftAvailable: true,
    // MOR-5172: the read-side `filter_width_readback` tag is served beside
    // the write-side `filter_width` (as the real IC-7300 server does).
    capabilities: ['af_level', 'agc', 'attenuator', 'audio', 'band_edge', 'break_in',
      'bsr', 'compressor', 'cw', 'data_mode', 'dial_lock', 'filter_shape', 'filter_width',
      'filter_width_readback',
      'ip_plus', 'meters', 'monitor', 'nb', 'notch', 'nr', 'pbt', 'power_control',
      'preamp', 'repeater_tone', 'rf_gain', 'rit', 'scan', 'scope', 'speech', 'split',
      'squelch', 'ssb_tx_bw', 'system_settings', 'tsql', 'tuner', 'tuning_step',
      'twin_peak', 'tx', 'vfo_equalize', 'vfo_swap', 'vox', 'xfc', 'xit'],
    meterCalibrations: { s_meter: [
      { raw: 0, actual: -54, label: 'S0' }, { raw: 120, actual: 0, label: 'S9' },
      { raw: 241, actual: 60, label: 'S9+60' },
    ] } };
  return { state, caps };
}

interface BootOptions {
  height?: number;
  theme?: 'nord' | 'github-light';
  locale?: 'en-US' | 'ru-RU' | 'ja-JP';
  extraCapabilities?: string[];
  absoluteVfoPair?: boolean;
  txState?: 'rx' | 'tx';
  txTargetSlot?: 'A' | 'B' | 'unknown';
  /** MOR-2545 PR3 e2e: patch the boot fixture before it is serialised into
   *  the page. The hosted scope row needs a hardware scope stamp (scope
   *  capability, source, observed scopeControls) the catalog fixtures do
   *  not carry — without it no `.spectrum-slot` renders and there is no
   *  hosted row at all (round-2 finding 2). */
  patch?: (state: ServerState, caps: Capabilities) => void;
  /** MOR-2674: fail the managed-transmit fetch so the status-bar TOT
   *  trigger sees a stale (unread) snapshot. */
  staleTot?: boolean;
  /** QA-only skin `?layout=flagship-probe` selects
   *  (`lib/stores/qa-cockpit-override.ts`). It is not a `CanonicalLayoutMode`,
   *  so the workspace `layout` this helper writes cannot carry it. */
  qaLayout?: 'flagship-probe';
}

async function boot(page: Page, layout: string, width: number, known: boolean, language = 'studioline', productionUnknown = false, topology?: TopologyId, options: BootOptions = {}) {
  const { state, caps } = topology ? catalogFixture(topology, known) : productionUnknown
    ? { state: structuredClone(mockState), caps: structuredClone(mockCapabilities) } : fixture(known);
  options.patch?.(state, caps);
  if (options.absoluteVfoPair) {
    const observed = (storePath: string) => ({ storePath, observed: true as const,
      freshness: 'fresh' as const, availability: 'available' as const, lastObservedMonotonic: 0 });
    state.main.vfoA = { freqHz: state.main.freqHz, mode: state.main.mode,
      filterNum: state.main.filter, dataMode: 0 };
    state.main.vfoB = structuredClone(state.main.unselectedVfo!);
    Object.assign(state, { txAntenna: 1, ritOn: false, ritTx: false, ritFreq: 0 });
    Object.assign(caps, { antennas: 1 });
    Object.assign(state.fieldStatus!, {
      'main.activeSlot': observed('main.activeSlot'),
      ...Object.fromEntries(['txAntenna', 'tunerStatus', 'ritOn', 'ritTx', 'ritFreq']
        .map(path => [path, observed(path)])),
      ...Object.fromEntries(['freqHz', 'mode', 'filterNum', 'dataMode'].flatMap(leaf =>
        (['vfoA', 'vfoB'] as const).map(slot => {
          const path = `main.${slot}.${leaf}`;
          return [path, observed(path)];
        }))),
    });
  }
  if (options.txTargetSlot) {
    state.split = true;
    state.txTarget = options.txTargetSlot === 'unknown'
      ? { status: 'unknown', reason: 'not-observed' }
      : {
          status: 'known', receiver: 'MAIN', slot: options.txTargetSlot,
          frequencyHz: options.txTargetSlot === 'A'
            ? state.main.vfoA?.freqHz ?? state.main.freqHz ?? null
            : state.main.vfoB?.freqHz ?? state.main.unselectedVfo?.freqHz ?? null,
        };
  }
  if (options.extraCapabilities) {
    const tags = (caps as unknown as { capabilities: string[] }).capabilities;
    (caps as unknown as { capabilities: string[] }).capabilities = [...new Set([...tags, ...options.extraCapabilities])];
  }
  const height = options.height ?? (width === 900 ? 900 : 1000);
  const theme = options.theme ?? (width === 900 ? 'github-light' : 'nord');
  const locale = options.locale ?? (width === 900 ? 'ru-RU' : 'en-US');
  await page.setViewportSize({ width, height });
  await page.addInitScript(({ state, layout, language, theme, locale }) => {
    // MOR-2218: activation seeds use the v2 per-skin map; a v1 global
    // `designLanguage` is dropped on read, never migrated.
    localStorage.setItem('rigplane:workspace', JSON.stringify({ version: 2, layout,
      designLanguageBySkin: { 'desktop-v2': language }, theme }));
    // MOR-6565: sdr-test is hidden in the shipped build; this opt-in
    // (`HIDDEN_LAYOUT_OPT_IN_KEY` in host-ui.ts) keeps it mounted for these rows.
    localStorage.setItem('rigplane:show-hidden-layouts', '1');
    localStorage.setItem('rigplane.i18n.locale', locale);
    const commands: unknown[] = [];
    Object.assign(window, { geometryCommands: commands });
    // State registration only: no outgoing radio/HTTP command is forwarded.
    class Socket extends EventTarget {
      static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
      readyState = 0; binaryType = 'arraybuffer'; bufferedAmount = 0;
      // Real local Core accepts the client's controller subprotocol
      // (docs/api/web.md); without the echo `ws-client.ts: _openSocket`
      // closes the channel right after open.
      protocol = '';
      onopen: ((e: Event) => void) | null = null;
      onmessage: ((e: MessageEvent) => void) | null = null;
      onclose: ((e: Event) => void) | null = null;
      constructor(public url: string, protocols: string[] = []) {
        super();
        this.protocol = protocols[0] ?? '';
        queueMicrotask(() => {
          this.readyState = 1;
          const open = new Event('open'); this.dispatchEvent(open); this.onopen?.(open);
          if (new URL(url, location.href).pathname === '/api/v1/ws') {
            const emit = (next: typeof state) => {
              const e = new MessageEvent('message', { data: JSON.stringify({ type: 'state_update',
                data: { type: 'full', data: next, revision: next.revision,
                  stateRevision: next.stateRevision, freshnessRevision: next.freshnessRevision,
                  observationSeq: next.observationSeq, stateContractVersion: next.stateContractVersion,
                  providerGeneration: next.providerGeneration } }) });
              this.dispatchEvent(e); this.onmessage?.(e);
            };
            emit(state);
            window.addEventListener('geometry-state', e => emit((e as CustomEvent<typeof state>).detail));
          }
        });
      }
      send(data: string) {
        const frame = JSON.parse(data);
        commands.push(frame);
        if (frame.type === 'controller_heartbeat') {
          // Real Core acks primary heartbeats; without acks the client
          // drops the session once the 6 s TTL passes. The generation is
          // the frozen `mockControllerGrant.generation`.
          const e = new MessageEvent('message', { data: JSON.stringify({ type: 'controller_heartbeat', generation: 0 }) });
          this.dispatchEvent(e); this.onmessage?.(e);
        }
      }
      close() { this.readyState = 3; const e = new Event('close'); this.dispatchEvent(e); this.onclose?.(e); }
    }
    Object.assign(window, { WebSocket: Socket });
  }, { state, layout, language, theme, locale });
  await page.route('**/api/**', route => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname === '/api/v1/controller') return fulfillControllerRoute(route);
    const name = pathname.split('/').pop();
    if (name === 'managed-transmit' && options.staleTot) {
      // MOR-2674: a failed refresh invalidates the TOT snapshot — the
      // trigger must stay unread (unlit), never a dash run.
      return route.fulfill({ status: 500, json: { error: 'stale-tot' } });
    }
    const body = name === 'state' ? state : name === 'capabilities' ? caps : name === 'info' ? mockInfo
      : name === 'managed-transmit' ? { schemaVersion: 1, sampledAt: new Date().toISOString(),
        managedTransmit: { status: 'available', intent: { kind: options.txState === 'tx' ? 'transmit' : 'rx' }, releaseRequired: false,
          lastError: null, lastActuation: null, abortErrors: [],
          tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null } },
        txObservation: { observedPtt: options.txState === 'tx' ? 'on' : 'off' } } : {};
    return route.fulfill({ json: body });
  });
  const qaLayout = options.qaLayout;
  await page.goto(`/?locale=${locale}${qaLayout ? `&layout=${qaLayout}` : ''}`, { waitUntil: 'networkidle' });
  const shell = qaLayout ? '[data-testid="flagship-geometry-probe"]'
    : width <= 640 ? '.m-layout, .m-landscape'
    : layout.startsWith('lcd') ? '.lcd-layout' : '.desktop-control-face';
  await expect(page.locator(shell).first()).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
}

async function focusWithoutActivation(page: Page, control: Locator) {
  // Focusing a disabled last button would leave focus on Unkey; re-focusing
  // the already-focused element would then fail to exercise scroll recovery.
  await page.evaluate(() => { if (document.activeElement instanceof HTMLElement) document.activeElement.blur(); });
  await control.focus();
  await expect(control).toBeInViewport();
  expect(await control.evaluate(e => {
    const b = e.getBoundingClientRect();
    const hit = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
    return document.activeElement === e && (hit === e || e.contains(hit));
  })).toBe(true);
}

const STANDARD_WIDTHS = [1440, 1200, 1024, 900] as const;
const STANDARD_TOPOLOGIES = ['topology-1-single', 'topology-2-main-sub'] as const;
const STANDARD_SHORT_CASES = [
  ['studioline', 'nord'], ['studioline', 'github-light'],
  ['fieldline', 'nord'], ['fieldline', 'github-light'],
] as const;
const ALL_STRUCTURAL_ACTION_CAPS = ['vfo_equalize', 'vfo_swap', 'speech'];

async function standardGeometry(page: Page) {
  const selectors = {
    root: '.desktop-control-face.standard-face',
    status: '.desktop-control-face.standard-face > .status-bar',
    receiver: '.desktop-control-face.standard-face [data-zone-id="receiver-deck"]',
    left: '.desktop-control-face.standard-face .desktop-controls-left',
    center: '.desktop-control-face.standard-face .desktop-controls-center',
    right: '.desktop-control-face.standard-face .desktop-controls-right',
    bottom: '.desktop-control-face.standard-face .standard-bottom-dock',
    meters: '.desktop-control-face.standard-face [data-panel-id="semantic-meters"]',
  } as const;
  const entries = await Promise.all(Object.entries(selectors).map(async ([name, selector]) => {
    const target = page.locator(selector).first();
    await expect(target, `${name} is painted`).toBeVisible();
    return [name, await target.evaluate(element => element.getBoundingClientRect().toJSON())] as const;
  }));
  const instruments = await page.locator('.standard-face .receiver-instrument').evaluateAll(elements =>
    elements.map(instrument => {
      const box = instrument.getBoundingClientRect();
      const meter = instrument.querySelector('[data-testid="receiver-s-meter"]')?.getBoundingClientRect();
      const primary = instrument.querySelector('[data-vfo-row="main"] [data-vfo-freq]');
      const secondary = instrument.querySelector('.slot-choice .vfo-freq');
      const textBox = (element: Element | null) => {
        if (!element) return null;
        const range = document.createRange();
        range.selectNodeContents(element);
        const rects = [...range.getClientRects()];
        const bounds = range.getBoundingClientRect();
        return {
          width: rects.reduce((sum, rect) => sum + rect.width, 0),
          height: Math.max(0, ...rects.map(rect => rect.height)),
          fontSize: Number.parseFloat(getComputedStyle(element).fontSize), rect: bounds.toJSON(),
        };
      };
      return {
        instrument: box.toJSON(), meter: meter?.toJSON() ?? null,
        primary: textBox(primary), secondary: textBox(secondary),
      };
    }));
  const horizontalClips = await page.locator(
    '.standard-face .receiver-instrument, .standard-face [data-testid="receiver-s-meter"], '
      + '.standard-face [data-vfo-freq], .standard-face .desktop-controls-left > *, '
      + '.standard-face .desktop-controls-center > *, .standard-face .desktop-controls-right > *, '
      + '.standard-face [data-zone-id="meters"] > *',
  ).evaluateAll(elements => {
    const viewportRight = document.documentElement.clientWidth;
    return elements.flatMap((element, index) => {
      const box = element.getBoundingClientRect();
      return box.width > 0 && (box.left < -1 || box.right > viewportRight + 1)
        ? [{ index, className: element.className, left: box.left, right: box.right, viewportRight }]
        : [];
    });
  });
  const receiverIntegrity = await page.locator(selectors.receiver).first().evaluate(receiver => {
    const zone = receiver.getBoundingClientRect();
    const tolerance = 1;
    const clippedOverflow = /(hidden|clip|auto|scroll)/;
    const descendants = [...receiver.querySelectorAll<HTMLElement>(
      '.receiver-instrument, [data-testid="receiver-s-meter"], [data-vfo-freq], '
        + '[data-instrument-bridge], '
        + '[data-instrument-bridge] [data-testid="vfo-shared-indicators"], '
        + '[data-instrument-bridge] [data-indicator-fact], [data-instrument-bridge] button, '
        + '[data-instrument-bridge] [data-testid="vfo-split-digest"], '
        + '[data-instrument-bridge] [data-split-rx], [data-instrument-bridge] [data-split-tx]',
    )].filter(element => {
      if (element.closest('.sr-only')) return false;
      const style = getComputedStyle(element);
      const box = element.getBoundingClientRect();
      return style.display !== 'none' && style.visibility !== 'hidden' && box.width > 0 && box.height > 0;
    });
    const describe = (element: HTMLElement) => element.getAttribute('data-dual-action')
      ?? element.getAttribute('data-testid') ?? element.getAttribute('data-indicator-fact')
      ?? element.className ?? element.tagName;
    const outsideZone = descendants.flatMap(element => {
      const box = element.getBoundingClientRect();
      return box.left < zone.left - tolerance || box.right > zone.right + tolerance
        || box.top < zone.top - tolerance || box.bottom > zone.bottom + tolerance
        ? [{ target: describe(element), rect: box.toJSON(), zone: zone.toJSON() }] : [];
    });
    const ancestorClips = descendants.flatMap(element => {
      const box = element.getBoundingClientRect();
      for (let parent = element.parentElement; parent; parent = parent.parentElement) {
        const style = getComputedStyle(parent);
        const parentBox = parent.getBoundingClientRect();
        if (style.display === 'contents' || parentBox.width === 0 || parentBox.height === 0) continue;
        const clippedX = clippedOverflow.test(style.overflowX)
          && (box.left < parentBox.left - tolerance || box.right > parentBox.right + tolerance);
        const clippedY = clippedOverflow.test(style.overflowY)
          && (box.top < parentBox.top - tolerance || box.bottom > parentBox.bottom + tolerance);
        if (clippedX || clippedY) {
          return [{ target: describe(element), ancestor: describe(parent), axis: `${clippedX ? 'x' : ''}${clippedY ? 'y' : ''}` }];
        }
      }
      return [];
    });
    const textTargets = descendants.filter(element => element.matches(
      '[data-instrument-bridge] button, '
        + '[data-instrument-bridge] [data-indicator-fact], [data-instrument-bridge] [data-split-rx], '
        + '[data-instrument-bridge] [data-split-tx]',
    ));
    const textFailures = textTargets.flatMap(element => {
      if (element.matches('[data-indicator-fact="rf-authority"]')
        && ['receiving', 'unknown'].includes(element.dataset.indicatorRf ?? '')) return [];
      const range = document.createRange(); range.selectNodeContents(element);
      const text = range.getBoundingClientRect(); const owner = element.getBoundingClientRect();
      return text.width <= 0 || text.height <= 0 || text.left < owner.left - tolerance
        || text.right > owner.right + tolerance || text.top < owner.top - tolerance
        || text.bottom > owner.bottom + tolerance || text.top < zone.top - tolerance
        || text.bottom > zone.bottom + tolerance
        ? [{ target: describe(element), text: text.toJSON(), owner: owner.toJSON() }] : [];
    });
    const rfAuthorityFailures = [...receiver.querySelectorAll<HTMLElement>('[data-indicator-fact="rf-authority"]')]
      .flatMap(element => {
        const state = element.dataset.indicatorRf;
        const expected = state === 'transmitting' || state === 'uncertain' ? 'TX'
          : state === 'receiving' || state === 'unknown' ? '' : null;
        const owner = element.getBoundingClientRect();
        const actual = element.textContent?.trim() ?? '';
        return expected !== null && actual === expected && owner.width > 0 && owner.height > 0
          ? [] : [{ state, expected, actual, owner: owner.toJSON() }];
      });
    const hitFailures = descendants.filter(element => element.matches('[data-instrument-bridge] button'))
      .flatMap(element => {
        const box = element.getBoundingClientRect();
        const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
        return hit === element || (hit !== null && element.contains(hit)) ? []
          : [{ target: describe(element), hit: hit instanceof HTMLElement ? describe(hit) : null }];
      });
    const actionNames = descendants.filter(element => element.matches('[data-dual-action]'))
      .map(element => element.getAttribute('data-dual-action'));
    return {
      outsideZone, ancestorClips, textFailures, rfAuthorityFailures, hitFailures, actionNames,
      maxBottom: Math.max(zone.top, ...descendants.map(element => element.getBoundingClientRect().bottom)),
    };
  });
  return { boxes: Object.fromEntries(entries), instruments, horizontalClips, receiverIntegrity };
}

function expectStandardReceiverIntegrity(
  geometry: Awaited<ReturnType<typeof standardGeometry>>, bodyTop?: number,
) {
  expect.soft(geometry.receiverIntegrity.outsideZone, 'painted receiver descendants stay in their zone').toEqual([]);
  expect.soft(geometry.receiverIntegrity.ancestorClips, 'receiver descendants survive clipping ancestors').toEqual([]);
  expect.soft(geometry.receiverIntegrity.textFailures, 'bridge text ranges are painted and contained').toEqual([]);
  expect.soft(geometry.receiverIntegrity.rfAuthorityFailures, 'RF authority slots reserve space and show only TX states')
    .toEqual([]);
  expect.soft(geometry.receiverIntegrity.hitFailures, 'bridge controls are center-point hit-testable').toEqual([]);
  if (bodyTop !== undefined) {
    expect.soft(geometry.receiverIntegrity.maxBottom, 'receiver paint ends before the body row')
      .toBeLessThanOrEqual(bodyTop + 1);
  }
}

test.describe('MOR-2424 Standard v2.11.1 outer grid', () => {
  test('MOR-2458 keeps RX/TX geometry fixed and attributes TX only to the known split target', async ({ browser }, info) => {
    const capture = async (txState: 'rx' | 'tx', txTargetSlot: 'B' | 'unknown') => {
      const context = await browser.newContext();
      const page = await context.newPage();
      const browserErrors: string[] = [];
      page.on('console', message => {
        if (message.type() === 'error') browserErrors.push(`console: ${message.text()}`);
      });
      page.on('pageerror', error => browserErrors.push(`page: ${error.message}`));
      await boot(page, 'standard', 1440, true, 'studioline', false, undefined, {
        height: 900, absoluteVfoPair: true, txState, txTargetSlot,
      });
      const geometry = await standardGeometry(page);
      const stateName = `${txState}-${txTargetSlot}`;
      const stateScreenshot = info.outputPath(`mor2458-${stateName}.png`);
      await page.screenshot({ path: stateScreenshot, fullPage: true });
      await info.attach(`mor2458-${stateName}`, { path: stateScreenshot, contentType: 'image/png' });
      const targetBadges = await page.locator('[data-standard-vfo-slot] [data-chip="tx"][data-lit="true"]').evaluateAll(
        elements => elements.map(element => ({
          slot: element.closest('[data-standard-vfo-slot]')?.getAttribute('data-standard-vfo-slot'),
          text: element.textContent?.trim(),
        })),
      );
      const result = {
        geometry,
        targetBadges,
        vfoFacts: await page.locator('[data-standard-vfo-slot] [data-indicator-fact="tx"][data-lit="true"], [data-standard-vfo-slot] [data-indicator-fact="ant"], [data-standard-vfo-slot] [data-indicator-fact="rit"], [data-standard-vfo-slot] [data-indicator-fact="xit"]').evaluateAll(
          elements => elements.map(element => ({
            fact: element.getAttribute('data-indicator-fact'),
            slot: element.closest('[data-standard-vfo-slot]')?.getAttribute('data-standard-vfo-slot'),
          })),
        ),
        topTx: await page.getByTestId('global-tx-indication').count(),
        centerTx: await page.locator('.standard-pair-bridge [data-indicator-fact="rf-authority"], [data-vfo-tx-target-status]').count(),
        centerFacts: await page.locator('.standard-pair-bridge [data-indicator-fact], .standard-pair-bridge [data-vfo-operation-digest]').count(),
        ordinaryReasons: await page.locator('.standard-face [data-reason="tx-busy"], .standard-face [data-reason="radio-transmitting"]').evaluateAll(
          elements => elements.filter(element => !element.classList.contains('sr-only')
            && element.closest('.sr-only') === null
            && getComputedStyle(element).display !== 'none').length,
        ),
        meterClips: await page.locator('[data-panel-id="semantic-meters"]').evaluate(panel => ({
          panel: panel.scrollHeight > panel.clientHeight + 1,
          children: [...panel.querySelectorAll<HTMLElement>('.collapsible-content, .meters-surface, .meter-tile')]
            .filter(element => element.scrollHeight > element.clientHeight + 1
              || element.scrollWidth > element.clientWidth + 1)
            .map(element => element.className),
        })),
        txPanelFeedback: await page.locator('[data-panel-id="semantic-rx-tx"]').evaluate(panel => {
          const state = panel.querySelector<HTMLElement>('[data-testid="rx-tx-state"]')!;
          const key = panel.querySelector<HTMLElement>('[data-testid="rx-tx-key"]')!;
          const stateBox = state.getBoundingClientRect();
          const keyStyle = getComputedStyle(key);
          return {
            stateSrOnly: state.classList.contains('sr-only'),
            stateBox: { width: stateBox.width, height: stateBox.height },
            keyActive: key.getAttribute('data-active'),
            keyPressed: key.getAttribute('aria-pressed'),
            keyOpacity: keyStyle.opacity,
            keyBackground: keyStyle.backgroundColor,
            keyShadow: keyStyle.boxShadow,
          };
        }),
        rfFrontEndNbWidth: await page.locator(
          '[data-panel-id="semantic-rf-front-end"] [data-testid="dsp-nbWidth"]',
        ).count(),
        browserErrors,
        commands: await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] })
          .geometryCommands.filter(command => command.type === 'cmd')),
        overlay: null as null | {
          box: DOMRect; geometry: Awaited<ReturnType<typeof standardGeometry>>;
          gapBefore: number; gapAfter: number; rightBefore: number; rightAfter: number; scrollTop: number;
        },
      };
      if (txState === 'rx') {
        const trigger = page.getByRole('button', { name: 'VOX settings' });
        await trigger.click();
        const popover = page.getByTestId('standard-tx-settings-popover');
        await expect(popover).toBeVisible();
        const before = {
          trigger: await trigger.evaluate(element => element.getBoundingClientRect().toJSON()),
          popover: await popover.evaluate(element => element.getBoundingClientRect().toJSON()),
        };
        const rail = page.locator('.desktop-controls-right');
        const scrollTop = await rail.evaluate(element => {
          element.scrollTop = Math.min(element.scrollHeight - element.clientHeight, element.scrollTop + 80);
          return element.scrollTop;
        });
        expect(scrollTop).toBeGreaterThan(0);
        await expect.poll(async () => (await popover.boundingBox())?.y).not.toBe(before.popover.top);
        const after = {
          trigger: await trigger.evaluate(element => element.getBoundingClientRect().toJSON()),
          popover: await popover.evaluate(element => element.getBoundingClientRect().toJSON()),
        };
        result.overlay = {
          box: after.popover,
          geometry: await standardGeometry(page),
          gapBefore: before.popover.top - before.trigger.bottom,
          gapAfter: after.popover.top - after.trigger.bottom,
          rightBefore: before.trigger.right - before.popover.right,
          rightAfter: after.trigger.right - after.popover.right,
          scrollTop,
        };
        const overlayScreenshot = info.outputPath('mor2458-vox-overlay.png');
        await page.screenshot({ path: overlayScreenshot, fullPage: true });
        await info.attach('mor2458-vox-overlay', { path: overlayScreenshot, contentType: 'image/png' });
      }
      await context.close();
      return result;
    };
    const rx = await capture('rx', 'B');
    const tx = await capture('tx', 'B');
    const unknown = await capture('tx', 'unknown');
    await info.attach('mor2458-rx-tx-geometry', {
      body: JSON.stringify({ rx, tx, unknown }, null, 2), contentType: 'application/json',
    });
    const stableGeometry = (geometry: typeof rx.geometry) => {
      const boxes = geometry.boxes as Record<string, DOMRect>;
      return { receiver: boxes.receiver, left: boxes.left, center: boxes.center,
        right: boxes.right, bottom: boxes.bottom, meters: boxes.meters };
    };
    const stable = (entry: typeof rx) => stableGeometry(entry.geometry);
    expect(stable(tx)).toEqual(stable(rx));
    expect(stableGeometry(rx.overlay!.geometry)).toEqual(stable(rx));
    expect(rx.overlay!.box.left).toBeGreaterThanOrEqual(8);
    expect(rx.overlay!.box.top).toBeGreaterThanOrEqual(8);
    expect(rx.overlay!.box.right).toBeLessThanOrEqual(1432);
    expect(rx.overlay!.box.bottom).toBeLessThanOrEqual(892);
    expect(rx.overlay!.gapAfter).toBeCloseTo(rx.overlay!.gapBefore, 1);
    expect(rx.overlay!.rightAfter).toBeCloseTo(rx.overlay!.rightBefore, 1);
    expect(tx.targetBadges).toEqual([{ slot: 'B', text: 'TX' }]);
    expect(rx.targetBadges).toEqual([]);
    expect(unknown.targetBadges).toEqual([]);
    for (const result of [rx, tx]) {
      expect(result.vfoFacts).toEqual(expect.arrayContaining([
        { fact: 'rit', slot: 'A' }, { fact: 'xit', slot: 'A' },
      ]));
      expect(result.vfoFacts.some(({ fact }) => fact === 'ant')).toBe(false);
    }
    expect(rx.vfoFacts.some(({ fact }) => fact === 'tx')).toBe(false);
    expect(tx.vfoFacts).toEqual(expect.arrayContaining([{ fact: 'tx', slot: 'B' }]));
    expect(unknown.vfoFacts.some(({ fact }) => fact === 'tx')).toBe(false);
    expect(tx.txPanelFeedback).toMatchObject({
      stateSrOnly: true,
      keyActive: 'true',
      keyPressed: 'true',
      keyOpacity: '1',
    });
    expect(tx.txPanelFeedback.stateBox.width).toBeLessThanOrEqual(1);
    expect(tx.txPanelFeedback.stateBox.height).toBeLessThanOrEqual(1);
    expect(tx.txPanelFeedback.keyBackground).not.toBe('rgba(0, 0, 0, 0)');
    expect(tx.txPanelFeedback.keyShadow).not.toBe('none');
    for (const result of [rx, tx, unknown]) {
      expect(result.topTx).toBe(0);
      expect(result.centerTx).toBe(0);
      expect(result.centerFacts).toBe(0);
      expect(result.ordinaryReasons).toBe(0);
      expect(result.meterClips).toEqual({ panel: false, children: [] });
      expect(result.rfFrontEndNbWidth).toBe(0);
      expect(result.browserErrors).toEqual([]);
      expect(result.commands).toEqual([]);
    }
  });

  for (const width of [900, 1024, 1200, 1700] as const) {
    test(`Standard ${width} compact absolute VFO pair keeps every bridge control`, async ({ page }, info) => {
      await boot(page, 'standard', width, true, 'studioline', false, undefined, {
        height: 1000, extraCapabilities: ALL_STRUCTURAL_ACTION_CAPS, absoluteVfoPair: true,
      });
      const panel = page.getByTestId('vfo-instrument-panel');
      const cards = page.locator('[data-standard-vfo-slot]');
      await expect(cards).toHaveCount(2);
      const geometry = await panel.evaluate(element => {
        const rect = (target: Element) => target.getBoundingClientRect().toJSON();
        const cardRects = [...element.querySelectorAll('[data-standard-vfo-slot]')].map(rect);
        return {
          panel: rect(element), cards: cardRects,
          overflow: element.scrollWidth > element.clientWidth + 1,
          cardOverflow: [...element.querySelectorAll<HTMLElement>('[data-standard-vfo-slot]')]
            .map(card => {
              const cardBox = card.getBoundingClientRect();
              return [...card.querySelectorAll<HTMLElement>('[data-vfo-row], [data-vfo-row] *')]
              .filter(target => {
                // A `display: contents` wrapper (e.g. .frequency-readout-content)
                // generates no box: its rect is 0/0/0/0 and it cannot be clipped.
                // getClientRects() stays empty for it (and for display: none)
                // while a real zero-width box still reports one rect.
                if (target.getClientRects().length === 0) return false;
                // Screen-reader-only text is 1px by contract; its scrollWidth is
                // not ink (the same exclusion bridgeOverflow applies).
                if (target.closest('.sr-only')) return false;
                const style = getComputedStyle(target);
                const box = target.getBoundingClientRect();
                // The tray tabs hang from the panel's top edge by design
                // (MOR-2509): the top edge is exempt for the tray row only.
                const tray = target.closest('[data-vfo-row="tray"]') !== null;
                return style.display !== 'none' && style.visibility !== 'hidden'
                  && (target.scrollWidth > target.clientWidth + 1
                    || box.left < cardBox.left - 1 || box.right > cardBox.right + 1
                    || (!tray && box.top < cardBox.top - 1) || box.bottom > cardBox.bottom + 1);
              }).map(target => ({ target: target.className ?? target.tagName,
                scrollWidth: target.scrollWidth, clientWidth: target.clientWidth,
                rect: target.getBoundingClientRect().toJSON(), card: cardBox.toJSON() }));
            }),
          bridgeOverflow: [...element.querySelectorAll<HTMLElement>('[data-instrument-bridge] *')]
            .filter(target => !target.closest('.sr-only') && target.scrollWidth > target.clientWidth + 1)
            .map(target => ({
              action: target.getAttribute('data-dual-action'), text: target.textContent?.trim(),
              className: target.className, scrollWidth: target.scrollWidth,
              clientWidth: target.clientWidth, rect: rect(target),
              minWidth: getComputedStyle(target).minWidth,
            })),
        };
      });
      await info.attach('compact-vfo-pair', { body: JSON.stringify(geometry), contentType: 'application/json' });
      if (width > 1050) {
        // Ceiling = the tallest normal-mode panel this fixture produces (every
        // structural capability: six annunciators wrap to a second line at
        // 1200 px), measured 215.75 px on the build host at commit d6816b8b —
        // the `compact-vfo-pair` attachment of this test carries `panel.height`.
        expect.soft(geometry.panel.height, 'the full Standard VFO row stays compact').toBeLessThanOrEqual(216);
        expect.soft(geometry.cards[0].top, 'A and B cards start together').toBeCloseTo(geometry.cards[1].top, 0);
        expect.soft(geometry.cards[0].bottom, 'A and B cards end together').toBeCloseTo(geometry.cards[1].bottom, 0);
      }
      expect.soft(geometry.overflow, 'the VFO pair does not overflow its row').toBe(false);
      expect.soft(geometry.cardOverflow, 'both full card strips fit without clipped descendants').toEqual([[], []]);
      expect.soft(geometry.bridgeOverflow, 'every bridge item fits its assigned cell').toEqual([]);
      await expect(page.locator('[data-standard-select-vfo]')).toHaveCount(2);
      await expect(page.locator('[data-vfo-split]')).toBeVisible();
      // MOR-2509 round 2: SPEAK and the QUICK keys left the bridge (MOR-2538
      // remainder); the momentary row is exactly M⇄S / M=S.
      for (const action of ['equalize', 'swap']) {
        await expect(page.locator(`[data-dual-action="${action}"]`)).toBeVisible();
      }
      const bridge = page.locator('[data-instrument-bridge]');
      await expect(bridge.locator('[data-indicator-fact], [data-vfo-operation-digest]')).toHaveCount(0);
      await expect(cards.locator('[data-chip="tx"][data-lit="true"]')).toHaveCount(0);
      const dspRows = cards.locator('[data-vfo-row="dsp"]');
      await expect(dspRows).toHaveCount(2);
      const receiverRows = cards.locator('[data-vfo-row="receiver"]');
      await expect(receiverRows).toHaveCount(2);
      await expect(receiverRows.nth(0).locator('.mode-badge-wrapper')).toHaveAttribute('data-vfo-controls-disabled', 'false');
      await expect(receiverRows.nth(1).locator('.mode-badge-wrapper')).toHaveAttribute('data-vfo-controls-disabled', 'true');
      await expect(receiverRows.nth(0)).toContainText(/CW.*FIL3/);
      await expect(receiverRows.nth(1)).toContainText(/USB.*FIL1/);
      await expect(cards.locator('[data-indicator-fact="ant"]')).toHaveCount(0);
      for (const fact of ['rit', 'xit']) {
        await expect(cards.nth(0).locator(`[data-indicator-fact="${fact}"]`)).toBeVisible();
        await expect(cards.nth(1).locator(`[data-indicator-fact="${fact}"]`)).toHaveCount(0);
      }
      expect(await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] })
        .geometryCommands.filter(c => c.type === 'cmd'))).toEqual([]);
      const screenshot = info.outputPath(`compact-vfo-pair-${width}.png`);
      await page.screenshot({ path: screenshot, fullPage: true });
      await info.attach('compact-vfo-pair-screenshot', { path: screenshot, contentType: 'image/png' });
    });
  }

  // MOR-6727: the two-VFO header at 1600 px and below — the absolute (A/B
  // known) pair keeps its two full cards, the unknown-identity pair renders
  // one full card plus the compact second row, or the card alone when the
  // second record is empty. All must keep every readout inside its own card
  // at the 1600, 1280 and 1000 px decks.
  for (const width of [1600, 1280, 1000] as const) {
    for (const pair of ['absolute', 'unknown-identity', 'unknown-identity-empty-second'] as const) {
      test(`Standard ${width} two-VFO header ${pair} pair keeps every readout inside its card`, async ({ page }, info) => {
        await boot(page, 'standard', width, true, 'studioline', false, undefined, {
          height: 1000, extraCapabilities: ALL_STRUCTURAL_ACTION_CAPS, absoluteVfoPair: pair === 'absolute',
          patch: pair !== 'unknown-identity-empty-second' ? undefined : (state) => {
            delete state.main.unselectedVfo;
            for (const path of Object.keys(state.fieldStatus!)) {
              if (path.startsWith('main.unselectedVfo')) delete state.fieldStatus![path];
            }
          },
        });
        const panel = page.getByTestId('vfo-instrument-panel');
        await expect(panel).toBeVisible();
        if (pair === 'absolute') {
          await expect(page.locator('[data-standard-vfo-slot]')).toHaveCount(2);
          await expect(page.locator('[data-compact-secondary]')).toHaveCount(0);
        } else if (pair === 'unknown-identity') {
          await expect(page.locator('[data-standard-vfo-slot]')).toHaveCount(0);
          await expect(page.locator('[data-compact-secondary]')).toHaveCount(1);
          // The compact readout is whole but never competes with the active one.
          const size = (target: Locator) => target.evaluate(e => parseFloat(getComputedStyle(e).fontSize));
          expect(await size(panel.locator('[data-compact-secondary] .vfo-freq')))
            .toBeLessThan(await size(panel.locator('[data-vfo-active="true"] .vfo-freq')));
          if (width === 1000) {
            const active = (await panel.locator('[data-vfo-active="true"]').boundingBox())!;
            const row = (await panel.locator('[data-compact-secondary]').boundingBox())!;
            expect(row.y, 'the compact row takes its own line').toBeGreaterThanOrEqual(active.y + active.height);
          }
        } else {
          // The pair layout with an empty second record: no column, no tile.
          await expect(panel.locator('.standard-pair-bridge')).toHaveCount(1);
          await expect(page.locator('[data-compact-secondary]')).toHaveCount(0);
          await expect(panel.locator('[data-vfo-tile]')).toHaveCount(1);
        }
        const deck = await standardGeometry(page);
        const deckBoxes = deck.boxes as Record<string, DOMRect>;
        const bodyTop = Math.min(deckBoxes.left.y, deckBoxes.center.y, deckBoxes.right.y);
        expectStandardReceiverIntegrity(deck, bodyTop);
        const geometry = await panel.evaluate(element => {
          const rect = (target: Element) => target.getBoundingClientRect().toJSON();
          const cardRects = [...element.querySelectorAll('.receiver-instrument')].map(rect);
          return {
            panel: rect(element), cards: cardRects,
            overflow: element.scrollWidth > element.clientWidth + 1,
            cardOverflow: [...element.querySelectorAll<HTMLElement>('.receiver-instrument')]
              .map(card => {
                const cardBox = card.getBoundingClientRect();
                return [...card.querySelectorAll<HTMLElement>(
                  '[data-vfo-row], [data-vfo-row] *, .vfo-compact-row, .vfo-compact-row *',
                )]
                .filter(target => {
                  // A `display: contents` wrapper (e.g. .frequency-readout-content)
                  // generates no box: its rect is 0/0/0/0 and it cannot be clipped.
                  // getClientRects() stays empty for it (and for display: none)
                  // while a real zero-width box still reports one rect.
                  if (target.getClientRects().length === 0) return false;
                  // Screen-reader-only text is 1px by contract; its scrollWidth is
                  // not ink (the same exclusion bridgeOverflow applies).
                  if (target.closest('.sr-only')) return false;
                  const style = getComputedStyle(target);
                  const box = target.getBoundingClientRect();
                  // The tray tabs hang from the panel's top edge by design
                  // (MOR-2509): the top edge is exempt for the tray row only.
                  const tray = target.closest('[data-vfo-row="tray"]') !== null;
                  return style.display !== 'none' && style.visibility !== 'hidden'
                    && (target.scrollWidth > target.clientWidth + 1
                      || box.left < cardBox.left - 1 || box.right > cardBox.right + 1
                      || (!tray && box.top < cardBox.top - 1) || box.bottom > cardBox.bottom + 1);
                }).map(target => ({ target: target.className ?? target.tagName,
                  scrollWidth: target.scrollWidth, clientWidth: target.clientWidth,
                  rect: target.getBoundingClientRect().toJSON(), card: cardBox.toJSON() }));
              }),
            bridgeOverflow: [...element.querySelectorAll<HTMLElement>('[data-instrument-bridge] *')]
              .filter(target => !target.closest('.sr-only') && target.scrollWidth > target.clientWidth + 1)
              .map(target => ({
                action: target.getAttribute('data-dual-action'), text: target.textContent?.trim(),
                className: target.className, scrollWidth: target.scrollWidth,
                clientWidth: target.clientWidth, rect: rect(target),
                minWidth: getComputedStyle(target).minWidth,
              })),
          };
        });
        await info.attach(`two-vfo-header-${pair}-${width}`, { body: JSON.stringify(geometry), contentType: 'application/json' });
        expect.soft(geometry.overflow, 'the VFO pair does not overflow its row').toBe(false);
        expect.soft(geometry.cardOverflow, 'both pair rows fit without clipped descendants')
          .toEqual(pair === 'unknown-identity-empty-second' ? [[]] : [[], []]);
        expect.soft(geometry.bridgeOverflow, 'every bridge item fits its assigned cell').toEqual([]);
        expect(await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] })
          .geometryCommands.filter(c => c.type === 'cmd'))).toEqual([]);
        const screenshot = info.outputPath(`two-vfo-header-${pair}-${width}.png`);
        await page.screenshot({ path: screenshot, fullPage: true });
        await info.attach('two-vfo-header-screenshot', { path: screenshot, contentType: 'image/png' });
      });
    }
  }

  for (const width of STANDARD_WIDTHS) for (const topology of STANDARD_TOPOLOGIES) {
    test(`standard ${width} ${topology} painted grid`, async ({ page }, info) => {
      await boot(page, 'standard', width, true, 'studioline', false, topology);
      const root = page.locator('.desktop-control-face');
      await expect(root).toHaveClass(/standard-face/);
      await expect(root).not.toHaveClass(/sdr-test/);
      await expect(page.locator('[data-vfo-appearance]').first()).toHaveAttribute('data-vfo-appearance', 'standard');
      await expect(page.locator('[data-vfo-tile]')).toHaveCount(topology === 'topology-1-single' ? 1 : 2);
      const expectedRows = topology === 'topology-1-single'
        ? ['tray', 'receiver', 'main', 'under']
        : ['tray', 'receiver', 'main', 'under', 'dsp'];
      expect(await page.locator('.receiver-instrument').evaluateAll(instruments => instruments.map(instrument =>
        [...instrument.querySelectorAll<HTMLElement>('[data-vfo-row]')]
          .map(row => row.dataset.vfoRow),
      ))).toEqual(topology === 'topology-1-single' ? [expectedRows] : [expectedRows, expectedRows]);
      const geometry = await standardGeometry(page);
      const boxes = geometry.boxes as Record<string, DOMRect>;
      expect.soft(boxes.receiver.y, 'receiver deck follows status').toBeGreaterThanOrEqual(boxes.status.y + boxes.status.height - 1);
      const bodyTop = Math.min(boxes.left.y, boxes.center.y, boxes.right.y);
      const bodyBottom = Math.max(
        boxes.left.y + boxes.left.height, boxes.center.y + boxes.center.height,
        boxes.right.y + boxes.right.height,
      );
      expect.soft(bodyTop, 'outer-grid body follows the receiver deck').toBeGreaterThanOrEqual(boxes.receiver.y + boxes.receiver.height - 1);
      expect.soft(boxes.meters.y, 'meters follow the outer-grid body').toBeGreaterThanOrEqual(bodyBottom - 1);
      expect.soft(boxes.meters.x, 'meters start at the full-width bottom dock').toBeCloseTo(boxes.bottom.x, 0);
      expect.soft(boxes.meters.width, 'meters span the full-width bottom dock').toBeCloseTo(boxes.bottom.width, 0);
      if (width > 1024) {
        const sideWidth = width <= 1200 ? 208 : 228;
        expect.soft(boxes.receiver.height, 'wide Standard receiver row keeps its 200px floor').toBeGreaterThanOrEqual(199);
        expect.soft(boxes.left.width).toBeCloseTo(sideWidth, 0);
        expect.soft(boxes.right.width).toBeCloseTo(sideWidth, 0);
        expect.soft(boxes.left.y).toBeCloseTo(boxes.center.y, 0);
        expect.soft(boxes.center.y).toBeCloseTo(boxes.right.y, 0);
        expect.soft(boxes.left.x + boxes.left.width).toBeLessThan(boxes.center.x);
        expect.soft(boxes.center.x + boxes.center.width).toBeLessThan(boxes.right.x);
      } else {
        expect.soft(boxes.left.x).toBeCloseTo(boxes.center.x, 0);
        expect.soft(boxes.center.x).toBeCloseTo(boxes.right.x, 0);
        expect.soft(boxes.left.y + boxes.left.height).toBeLessThanOrEqual(boxes.center.y + 1);
        expect.soft(boxes.center.y + boxes.center.height).toBeLessThanOrEqual(boxes.right.y + 1);
        expect.soft(boxes.right.y + boxes.right.height).toBeLessThanOrEqual(boxes.meters.y + 1);
      }
      expect.soft(geometry.horizontalClips, 'painted Standard descendants fit horizontally').toEqual([]);
      expectStandardReceiverIntegrity(geometry, bodyTop);
      for (const instrument of geometry.instruments) {
        expect.soft(instrument.meter?.width ?? 0, 'receiver meter is painted').toBeGreaterThan(0);
        expect.soft(instrument.meter?.height ?? 0, 'receiver meter is painted').toBeGreaterThan(0);
        expect.soft(instrument.primary?.width ?? 0, 'primary frequency glyphs are painted').toBeGreaterThan(0);
        expect.soft(instrument.primary?.height ?? 0, 'primary frequency glyphs are painted').toBeGreaterThan(0);
        expect.soft(instrument.meter!.left).toBeGreaterThanOrEqual(instrument.instrument.left - 1);
        expect.soft(instrument.meter!.right).toBeLessThanOrEqual(instrument.instrument.right + 1);
        expect.soft(instrument.primary!.rect.left).toBeGreaterThanOrEqual(instrument.instrument.left - 1);
        expect.soft(instrument.primary!.rect.right).toBeLessThanOrEqual(instrument.instrument.right + 1);
        if (instrument.secondary) expect.soft(instrument.primary!.fontSize).toBeGreaterThan(instrument.secondary.fontSize);
      }
      if (topology === 'topology-2-main-sub') await expect(page.locator('.standard-face .spectrum-panel')).toBeVisible();
      if (width === 1440) {
        // MOR-2509: the digits themselves must compute a bold weight — the
        // language's hero-numeral 200 must lose to the deck's token.
        const digits = page.locator('[data-vfo-row="main"] .digit');
        await expect(digits.first()).toBeVisible();
        const digitWeight = await digits.first()
          .evaluate((digit) => Number.parseInt(getComputedStyle(digit).fontWeight, 10));
        expect.soft(digitWeight, 'the readout digits compute >= 700 weight').toBeGreaterThanOrEqual(700);
      }
      const unkey = page.getByTestId('rx-tx-unkey');
      await expect(unkey).toHaveCount(1);
      await focusWithoutActivation(page, unkey);
      expect(await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] }).geometryCommands.filter(c => c.type === 'cmd'))).toEqual([]);
      await info.attach('standard-grid-bounds', { body: JSON.stringify(geometry, null, 2), contentType: 'application/json' });
      const screenshot = info.outputPath('standard-grid.png');
      await page.screenshot({ path: screenshot, fullPage: true });
      await info.attach('standard-grid', { path: screenshot, contentType: 'image/png' });
    });
  }

  test('keeps legacy side-panel headers inside their scrollable panel boxes', async ({ page }) => {
    await boot(page, 'standard', 1440, true, 'studioline', false, undefined, {
      height: 800,
    });

    for (const [ownerClass, panelId] of [
      ['standard-panel-owner-left', 'band'],
      ['standard-panel-owner-right', 'audio-scope'],
    ] as const) {
      const panel = page.locator(`.${ownerClass} [data-panel-id="${panelId}"]`);
      await expect(panel).toHaveCount(1);
      const geometry = await panel.evaluate(element => {
        const panelRect = element.getBoundingClientRect();
        const headerRect = element.querySelector('.panel-header-row')!.getBoundingClientRect();
        return { panel: panelRect.toJSON(), header: headerRect.toJSON() };
      });

      expect(geometry.panel.height, `${panelId} panel contains its header`)
        .toBeGreaterThanOrEqual(geometry.header.height);
      expect(geometry.header.top, `${panelId} header starts inside its panel`)
        .toBeGreaterThanOrEqual(geometry.panel.top - 1);
      expect(geometry.header.bottom, `${panelId} header ends inside its panel`)
        .toBeLessThanOrEqual(geometry.panel.bottom + 1);
    }
  });

  // The side columns are scroll containers, but while they stayed
  // `position: static` their absolutely positioned descendants (visually
  // hidden `.sr-only` text) took `.radio-layout` as their containing
  // block, bypassed the columns' scroll boxes and extended the grid's
  // scrollable overflow: on the live stand the layout scrolled by 291px
  // at 2000×1157 (scrollHeight 1448 vs 1157) and 570px at 1440×900
  // (1470 vs 900) with empty space below the station meters. Positioning
  // the columns anchors those descendants to the column, so only the
  // columns scroll. 1280×720 is deliberately not asserted; the Standard
  // template documents that short viewports scroll instead of overlapping
  // the meters dock.
  for (const [width, height] of [[2000, 1157], [1440, 900]] as const) {
    test(`standard ${width}x${height} contains its side columns; the layout does not scroll`, async ({ page }) => {
      await boot(page, 'standard', width, true, 'studioline', false, undefined, { height });
      const overflow = await page.evaluate(() => {
        const layout = document.querySelector('.radio-layout.desktop-control-face.standard-face')!;
        return {
          layout: layout.scrollHeight - layout.clientHeight,
          document: document.documentElement.scrollHeight - window.innerHeight,
        };
      });
      expect(overflow.layout, `${width}x${height}: the layout grid fits without scrolling`)
        .toBeLessThanOrEqual(1);
      expect(overflow.document, `${width}x${height}: the document does not scroll`)
        .toBeLessThanOrEqual(1);
    });
  }

  // The containment half of the fix: a positioned column must still scroll
  // its own taller content. Only the right column is asserted, and only at
  // 1440×900.
  test('standard 1440x900 side column still scrolls its own content', async ({ page }) => {
    await boot(page, 'standard', 1440, true, 'studioline', false, undefined, { height: 900 });
    const rail = page.locator('.desktop-control-face.standard-face .desktop-controls-right');
    const scrollTop = await rail.evaluate(element => {
      element.scrollTop = Math.min(element.scrollHeight - element.clientHeight, element.scrollTop + 40);
      return element.scrollTop;
    });
    expect(scrollTop, 'the right column scrolls its own content').toBeGreaterThan(0);
  });

  test('crosses the 1200 and 1024 Standard thresholds without changing routes', async ({ page }) => {
    await boot(page, 'standard', 1201, true, 'studioline', false, 'topology-1-single');
    const root = page.locator('.desktop-control-face.standard-face');
    const left = page.locator('.standard-face .desktop-controls-left');
    const center = page.locator('.standard-face .desktop-controls-center');
    expect((await left.boundingBox())!.width).toBeCloseTo(228, 0);
    expectStandardReceiverIntegrity(await standardGeometry(page));
    await page.setViewportSize({ width: 1200, height: 1000 });
    expect((await left.boundingBox())!.width).toBeCloseTo(208, 0);
    expectStandardReceiverIntegrity(await standardGeometry(page));
    await page.setViewportSize({ width: 1025, height: 1000 });
    expect((await left.boundingBox())!.y).toBeCloseTo((await center.boundingBox())!.y, 0);
    expectStandardReceiverIntegrity(await standardGeometry(page));
    await page.setViewportSize({ width: 1024, height: 1000 });
    expect((await left.boundingBox())!.y + (await left.boundingBox())!.height)
      .toBeLessThanOrEqual((await center.boundingBox())!.y + 1);
    expectStandardReceiverIntegrity(await standardGeometry(page));
    await expect(root).toHaveClass(/standard-face/);
  });

  for (const [language, theme] of STANDARD_SHORT_CASES) for (const locale of ['en-US', 'ru-RU'] as const) {
    test(`standard 1280x800 ${language} ${theme} ${locale} contains the full bridge`, async ({ page }) => {
      const known = locale === 'en-US';
      await boot(page, 'standard', 1280, known, language, false, 'topology-2-main-sub', {
        height: 800, theme, locale, extraCapabilities: ALL_STRUCTURAL_ACTION_CAPS,
      });
      const geometry = await standardGeometry(page);
      const boxes = geometry.boxes as Record<string, DOMRect>;
      const bodyTop = Math.min(boxes.left.y, boxes.center.y, boxes.right.y);
      expectStandardReceiverIntegrity(geometry, bodyTop);
      // Round-2 bridge inventory (MOR-2509): MAIN/SUB segments then the
      // momentary pair; SPEAK and the QUICK keys are removed entirely.
      expect(geometry.receiverIntegrity.actionNames).toEqual(['main', 'sub', 'swap', 'equalize']);
      if (known) {
        const digits = page.locator('[data-vfo-row="main"] .digit');
        await expect(digits.first()).toBeVisible();
        const digitWeight = await digits.first()
          .evaluate((digit) => Number.parseInt(getComputedStyle(digit).fontWeight, 10));
        expect.soft(digitWeight, 'the readout digits compute >= 700 weight').toBeGreaterThanOrEqual(700);
      }
      expect(await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] })
        .geometryCommands.filter(c => c.type === 'cmd'))).toEqual([]);
    });
  }

  for (const [width, expectedNarrow] of [[1280, false], [1200, false], [1024, true]] as const) {
    test(`standard ${width}px VFO panel ${expectedNarrow ? 'uses' : 'does not use'} narrow mode`, async ({ page }) => {
      await boot(page, 'standard', width, true, 'studioline', false, 'topology-2-main-sub', {
        height: 800, extraCapabilities: ALL_STRUCTURAL_ACTION_CAPS,
      });
      const panels = page.locator('.standard-face .receiver-instrument .panel');
      await expect(panels).toHaveCount(2);
      const geometry = await panels.evaluateAll(elements => elements.map(panel => {
        const meter = panel.querySelector<HTMLElement>('.smeter-row')!;
        return {
          panelWidth: panel.getBoundingClientRect().width,
          meterColumn: getComputedStyle(meter).gridColumnStart,
        };
      }));
      for (const panel of geometry) {
        expect(panel.meterColumn).toBe(expectedNarrow ? '1' : '3');
        if (expectedNarrow) expect(panel.panelWidth).toBeLessThanOrEqual(470);
        else expect(panel.panelWidth - 470).toBeGreaterThanOrEqual(8);
        // The compact boundary (520 px) decides the lamp widths: no probed
        // viewport may sit within 8 px of it either.
        expect(Math.abs(panel.panelWidth - 520)).toBeGreaterThanOrEqual(8);
      }
    });
  }

  test('inactive Standard VFO meter cancels the lit filter', async ({ page }) => {
    await boot(page, 'standard', 1280, true, 'studioline', false, 'topology-2-main-sub', {
      height: 800, extraCapabilities: ALL_STRUCTURAL_ACTION_CAPS,
    });
    const activeFill = page.locator('.standard-face .receiver-instrument .panel.active [data-meter-fill]').first();
    const inactiveFill = page.locator('.standard-face .receiver-instrument .panel:not(.active) [data-meter-fill]').first();
    await expect(activeFill).toBeAttached();
    await expect(inactiveFill).toBeAttached();
    expect(await activeFill.evaluate((element) => getComputedStyle(element).filter)).not.toBe('none');
    expect(await inactiveFill.evaluate((element) => getComputedStyle(element).filter)).toBe('none');
  });

  test('studioline light panel sheen stays below the tray content', async ({ page }) => {
    await boot(page, 'standard', 1280, true, 'studioline', false, 'topology-2-main-sub', {
      height: 800, theme: 'github-light', extraCapabilities: ALL_STRUCTURAL_ACTION_CAPS,
    });
    const tab = page.locator('.standard-face .receiver-instrument .panel .tray .tab').first();
    await expect(tab).toBeVisible();
    // Mirrors "keeps filled chip ink mode-independent while light mode owns a
    // light panel" and "the alive layer is token-owned, standard-only and
    // non-interactive" in VfoSurface.panel-rows.test.ts.
    expect(await tab.evaluate((element) => {
      const panel = element.closest('.panel');
      if (!panel) return { hitIsContent: false, sheenIsBeforeUnderContent: false, rowsPositioned: false, afterCarriesNoSheen: false };
      const box = element.getBoundingClientRect();
      const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
      const before = getComputedStyle(panel, '::before');
      const after = getComputedStyle(panel, '::after');
      return {
        hitIsContent: hit === element || element.contains(hit),
        // The light sheen is the ::before under-glass: a real background and
        // no z-index — paint order, not a negative z, puts it beneath the rows.
        sheenIsBeforeUnderContent: before.backgroundImage !== 'none' && before.zIndex === 'auto',
        // Every direct element child of the panel is positioned, which is
        // what lifts the content above the ::before under-glass.
        rowsPositioned: [...panel.children].every((child) => getComputedStyle(child).position !== 'static'),
        // Light mode nulls --dl-vfo-panel-sheen, so the ::after over-glass paints nothing.
        afterCarriesNoSheen: after.backgroundImage === 'none',
      };
    })).toEqual({ hitIsContent: true, sheenIsBeforeUnderContent: true, rowsPositioned: true, afterCarriesNoSheen: true });
  });

  for (const width of [1440, 1024] as const) {
    test(`SDR ${width} keeps its current desktop grid`, async ({ page }) => {
      await boot(page, 'sdr-test', width, true, 'studioline', false, 'topology-2-main-sub');
      const root = page.locator('.desktop-control-face');
      await expect(root).toHaveClass(/sdr-test/);
      await expect(root).not.toHaveClass(/standard-face/);
      await expect(page.locator('[data-vfo-appearance]').first()).toHaveAttribute('data-vfo-appearance', 'sdr');
      const left = await page.locator('.desktop-controls-left').boundingBox();
      const center = await page.locator('.desktop-controls-center').boundingBox();
      const right = await page.locator('.desktop-controls-right').boundingBox();
      expect(left!.y).toBeCloseTo(center!.y, 0);
      expect(center!.y).toBeCloseTo(right!.y, 0);
      expect(left!.x + left!.width).toBeLessThan(center!.x);
      expect(center!.x + center!.width).toBeLessThan(right!.x);
      expect(await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] }).geometryCommands.filter(c => c.type === 'cmd'))).toEqual([]);
    });
  }

  test('mobile keeps the mobile shell at 390px', async ({ page }) => {
    await boot(page, 'standard', 390, true, 'studioline', false, 'topology-1-single');
    await expect(page.locator('.m-layout, .m-landscape').first()).toBeVisible();
    await expect(page.locator('.desktop-control-face')).toHaveCount(0);
    expect(await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] }).geometryCommands.filter(c => c.type === 'cmd'))).toEqual([]);
  });
});

for (const layout of ['standard', 'sdr-test', 'lcd-scope', 'lcd-cockpit']) {
  for (const width of [900, 1440]) for (const known of [true, false]) {
    test(`${layout} ${width} ${known ? 'observed IC' : 'unknown'} geometry`, async ({ page }, info) => {
      const errors: string[] = []; page.on('pageerror', e => errors.push(String(e)));
      await boot(page, layout, width, known);
      if (layout === 'standard' && width === 900) {
        const panelRows = page.locator('.receiver-instrument [data-vfo-row]');
        await expect(panelRows.first(), '900px Standard cards paint their panel rows').toBeVisible();
        const stripFailures = await panelRows.evaluateAll(strips =>
          strips.flatMap(strip => {
            const card = strip.closest('.receiver-instrument')!.getBoundingClientRect();
            const box = strip.getBoundingClientRect();
            return strip.scrollWidth > strip.clientWidth + 1 || box.left < card.left - 1
              || box.right > card.right + 1 || box.top < card.top - 1 || box.bottom > card.bottom + 1
              ? [{ scrollWidth: strip.scrollWidth, clientWidth: strip.clientWidth,
                strip: box.toJSON(), card: card.toJSON() }] : [];
          }));
        expect.soft(stripFailures, '900px Standard cards keep every panel row contained').toEqual([]);
      }
      const unkey = page.getByTestId('rx-tx-unkey');
      await expect(unkey).toHaveCount(1);
      await expect(page.getByTestId('rx-tx-key')).toHaveCount(1);
      const boundsPath = info.outputPath('bounds.json');
      await writeFile(boundsPath, JSON.stringify(
        await page.locator('.desktop-controls-center,.desktop-controls-center .content-row,[data-zone-id="meters"],.lcd-slot,.lcd-scope,.lcd-filter-row,.lcd-vfo-row,.lcd-vfo-row .vfo-freq').evaluateAll(es => es.map(e => ({
          className: e.className, rect: e.getBoundingClientRect().toJSON(),
        }))), null, 2));
      await info.attach('bounds', { contentType: 'application/json', path: boundsPath });
      const semanticFrequency = page.locator('[data-vfo-freq]').first();
      if (known) await expect(semanticFrequency).toContainText('035');
      // MOR-2509: the Standard panel's unobserved readout paints no glyph.
      else await expect(semanticFrequency).toHaveText('');
      if (layout.startsWith('lcd')) {
        const scope = await page.locator('.lcd-frame .lcd-scope,.lcd-frame .lcd-filter-row').boundingBox();
        expect.soft(scope!.height, 'LCD keeps space for its scope').toBeGreaterThanOrEqual(80);
        const clips = await page.locator('.lcd-layout .semantic-slot').evaluate(slot => {
          const outer = slot.getBoundingClientRect();
          return [...slot.querySelectorAll('.vfo-tile,.receiver-indicators,.rx-tx-actions button')]
            .filter(e => { const r = e.getBoundingClientRect(); return r.left < outer.left - 1 || r.right > outer.right + 1 || e.scrollWidth > e.clientWidth + 1; })
            .map(e => e.className);
        });
        expect.soft(clips, 'LCD facts and actions fit the actual column').toEqual([]);
        const digits = page.locator('.lcd-frame .freq-active').first();
        await expect(digits).toContainText('035'); await expect(digits).toContainText('720');
        const clippedDigits = await digits.evaluate(group => [...group.children].filter(digit => {
          const r = digit.getBoundingClientRect();
          for (let p = digit.parentElement; p; p = p.parentElement) {
            const c = getComputedStyle(p); const b = p.getBoundingClientRect();
            if (/(hidden|clip|auto|scroll)/.test(c.overflowX) && (r.left < b.left - 1 || r.right > b.right + 1)) return true;
            if (/(hidden|clip|auto|scroll)/.test(c.overflowY) && (r.top < b.top - 1 || r.bottom > b.bottom + 1)) return true;
          }
          return false;
        }).map(e => e.textContent));
        expect.soft(clippedDigits, 'every frequency group survives clipping ancestors').toEqual([]);
        // MOR-2654: the ghost all-8s layer is a constant row (8888.888.888),
        // independent of the reading — the unread slot is exactly as wide as
        // any known one, so the first reading cannot move anything.
        const ghostText = await page.locator('.lcd-frame .freq-ghost').first().textContent();
        expect.soft(ghostText?.replace(/\s/g, ''), 'LCD ghost row keeps its constant slot count').toBe('8888.888.888');
        await page.locator('.lcd-layout .content-right').evaluate(e => { e.scrollTop = e.scrollHeight; });
      } else {
        const center = await page.locator('.desktop-controls-center .content-row').boundingBox();
        const metersLocator = layout === 'standard'
          ? page.locator('[data-panel-id="semantic-meters"]')
          : page.locator('[data-zone-id="meters"]');
        const meters = await metersLocator.boundingBox();
        // Mirrors `.desktop-controls-center { min-height: 320px }` in frontend/src/components-v2/layout/RadioLayout.svelte.
        const STANDARD_CENTER_COLUMN_FLOOR_PX = 320;
        // MOR-2545 PR2: the controls row and the status moved inside the
        // scope's toolbar, so the scope area now fills the center column's
        // own minimum. The floor is the larger of 280px and the column's
        // 320px floor minus the heights of the column's other children,
        // measured on the page.
        const scopeFloor = await page.locator('.desktop-controls-center').evaluate((column, columnFloorPx) => {
          let hosted: Element | null = column.querySelector('.content-row');
          while (hosted && hosted.parentElement !== column) hosted = hosted.parentElement;
          const othersHeight = [...column.children]
            .filter(child => child !== hosted)
            .reduce((sum, child) => sum + child.getBoundingClientRect().height, 0);
          return Math.max(280, columnFloorPx - othersHeight);
        }, STANDARD_CENTER_COLUMN_FLOOR_PX);
        expect.soft(center!.height, 'scope uses available space or its column floor (the column min-height left after its other children, at least 280px)')
          .toBeLessThanOrEqual(Math.max(scopeFloor, page.viewportSize()!.height - center!.y - meters!.height));
        expect.soft(center!.y + center!.height, 'scope ends before station meters').toBeLessThanOrEqual(meters!.y + 1);
        await metersLocator.scrollIntoViewIfNeeded();
        await expect(metersLocator).toBeInViewport();
        await page.locator('.desktop-controls-right').evaluate(e => { e.scrollTop = e.scrollHeight; });
      }
      await focusWithoutActivation(page, unkey);
      expect(errors).toEqual([]);
      expect(await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] }).geometryCommands.filter(c => c.type === 'cmd'))).toEqual([]);
      const screenshot = info.outputPath('geometry.png');
      await page.screenshot({ path: screenshot, fullPage: true });
      await info.attach('geometry', { path: screenshot, contentType: 'image/png' });
    });
  }
}

// MOR-2509: at 1100×800 the unstacked Standard grid leaves the center row
// less than its 320px floor, so the row keeps its min-content minimum and the
// page scrolls instead of the scope overlapping the station meters dock.
for (const known of [true, false]) {
  test(`standard 1100 ${known ? 'observed IC' : 'unknown'} scope ends before station meters`, async ({ page }) => {
    const errors: string[] = []; page.on('pageerror', e => errors.push(String(e)));
    await boot(page, 'standard', 1100, known, 'studioline', false, undefined, { height: 800 });
    const center = await page.locator('.desktop-controls-center .content-row').boundingBox();
    const meters = await page.locator('[data-panel-id="semantic-meters"]').boundingBox();
    expect.soft(center!.y + center!.height, 'scope ends before station meters').toBeLessThanOrEqual(meters!.y + 1);
    expect(errors).toEqual([]);
  });
}

// MOR-2649: an unread S-meter is an empty bar with no caption — the removed
// '?' placeholder ink cannot change the meter's box. The wrapper div would
// hide an inner change, so this measures the meter's OWN SVG element between
// an unknown (unread) and a known (read) fixture: width AND height must be
// identical, so a first reading cannot move the layout.
// MOR-2674: an unread (stale) TOT stays unlit, and the reserved minimum
// inline size on the value element holds the trigger at the same width as
// any known value — the first reading cannot move the status bar.
test('standard 1440 status-bar TOT trigger keeps its box between unread and read', async ({ page }) => {
  const triggerWidth = async (staleTot: boolean) => {
    await boot(page, 'standard', 1440, true, 'studioline', false, 'topology-1-single', { staleTot });
    return page.locator('[data-testid="managed-tot-trigger"]')
      .evaluate(element => element.getBoundingClientRect().width);
  };
  const knownWidth = await triggerWidth(false);
  const unknownWidth = await triggerWidth(true);
  expect(unknownWidth).toBe(knownWidth);
});

test('standard 1440 receiver S-meter keeps its box between unread and read', async ({ page }) => {
  const meterBox = async (known: boolean) => {
    await boot(page, 'standard', 1440, known, 'studioline', false, 'topology-1-single');
    return page.locator('[data-testid="receiver-s-meter"] svg')
      .evaluate(element => element.getBoundingClientRect().toJSON());
  };
  const knownBox = await meterBox(true);
  const unknownBox = await meterBox(false);
  expect(unknownBox.width).toBe(knownBox.width);
  expect(unknownBox.height).toBe(knownBox.height);
});

// MOR-2521: the station S caption's value and secondary spans keep their
// boxes, and the tile's own S-unit readout keeps its left edge, between an
// unread meter and two readings of different length ('S0' / '−127 dBm' and
// 'S9+30' / '−43 dBm' on the fixture's S0/S9/S9+60 table).
test('standard 1440 station S caption keeps its boxes between unread and two readings', async ({ page }) => {
  await boot(page, 'standard', 1440, true, 'studioline', false, 'topology-1-single');
  // Only the S meter changes between the emitted states: its field status
  // (unread) or its value.
  const emit = async (revision: number, sMeter: number | null) => {
    const { state } = catalogFixture('topology-1-single', true);
    if (sMeter === null) Object.assign(state.fieldStatus!, unobservedMeters(['main.sMeter']));
    else state.main.sMeter = sMeter;
    Object.assign(state, { revision, stateRevision: revision, freshnessRevision: revision,
      observationSeq: revision });
    await page.evaluate(next => window.dispatchEvent(new CustomEvent('geometry-state', { detail: next })), state);
  };
  const tile = page.locator('[data-testid="meter-signal"]');
  const measure = () => tile.evaluate(element => {
    const caption = [...element.querySelectorAll('.meter-native-caption')]
      .find(node => node.querySelector('.meter-native-label')?.textContent === 'S');
    const box = (selector: string) => {
      const rect = caption?.querySelector(selector)?.getBoundingClientRect();
      return rect ? { x: rect.x, width: rect.width } : null;
    };
    return {
      value: box('.meter-native-value'),
      secondary: box('.meter-native-secondary'),
      texts: [caption?.querySelector('.meter-native-value')?.textContent ?? null,
        caption?.querySelector('.meter-native-secondary')?.textContent ?? null],
      readoutX: element.querySelector('[data-meter-reading]')!.getBoundingClientRect().x,
    };
  });
  await emit(2, null);
  await expect.poll(async () => (await measure()).texts).toEqual(['', '']);
  const unread = await measure();
  expect(unread.value).not.toBeNull();
  expect(unread.secondary).not.toBeNull();
  const readings = [[-54, 'S0', '\u2212127 dBm'], [30, 'S9+30', '\u221243 dBm']] as const;
  const readoutXs: number[] = [];
  for (const [index, [sMeter, sUnit, dbm]] of readings.entries()) {
    await emit(index + 3, sMeter);
    await expect.poll(async () => (await measure()).texts).toEqual([sUnit, dbm]);
    const read = await measure();
    expect(read.value, `${sUnit} value box`).toEqual(unread.value);
    expect(read.secondary, `${dbm} secondary box`).toEqual(unread.secondary);
    readoutXs.push(read.readoutX);
  }
  expect(readoutXs[1], 'S-unit readout left edge').toBe(readoutXs[0]);
});

// MOR-2684: the band row's permit caption reserves ONE width in every
// state. The status slot is measured in the caption's own font (the `<small>`
// inherits the ambient, non-monospace font, so `ch` is not exact), and this
// comparison proves the caption's rendered width is identical between an
// unread, an allowed and a denied permit for the same band key: the first
// reading cannot move the band row. Mounted on the sdr-test face: its
// desktop-controls-left column renders the band surface's own fallback key
// row (the printed `<small>` captions), while desktop-v2's standard left
// column routes the same authority through `BandSelector`'s compact keys,
// which print no caption.
test('sdr-test 1440 band-choice permit caption keeps one width between unread, allowed and denied', async ({ page }) => {
  const captionWidths = async (patch?: (state: ServerState, caps: Capabilities) => void) => {
    await boot(page, 'sdr-test', 1440, true, 'studioline', false, 'topology-1-single', { patch });
    const captions = page.locator('[data-testid^="band-choice-permit-"]');
    await expect(captions.first()).toBeVisible();
    return captions.evaluateAll(nodes => Object.fromEntries(nodes.map(node => [
      node.getAttribute('data-testid'),
      node.getBoundingClientRect().width,
    ])) as Record<string, number>);
  };
  const allowed = await captionWidths((_state, caps) => {
    // The fixture ships only a 20m TX segment, so 40m's default reads
    // denied; add the 40m segment so BOTH defaults read allowed.
    caps.txBands = [...caps.txBands!, { start: 7000000, end: 7300000, name: '40m' }];
  });
  const denied = await captionWidths();
  const unread = await captionWidths((_state, caps) => {
    // No configured TX ranges at all: every default permit is unread.
    caps.txBands = null;
  });
  expect(Object.keys(allowed)).toEqual(Object.keys(denied));
  expect(Object.keys(allowed)).toEqual(Object.keys(unread));
  for (const [testid, width] of Object.entries(allowed)) {
    expect(denied[testid], `${testid} denied width`).toBe(width);
    expect(unread[testid], `${testid} unread width`).toBe(width);
  }
});

// MOR-2425/R41: the freshness cue is gone, so the claim is now the stronger
// one it used to approximate — the instrument's geometry does not move at all
// through a current → stale → current recovery, and no cue comes back.
for (const layout of ['standard', 'sdr-test']) for (const language of ['studioline', 'fieldline']) {
  test(`${layout} ${language} instrument geometry is fixed through recovery`, async ({ page }, info) => {
    await boot(page, layout, 1440, false, language, true);
    // SDR opts out of the selected design language; assert the actual production state.
    if (layout === 'standard') await expect(page.locator('html')).toHaveAttribute('data-design-language', language);
    else expect(await page.locator('html').getAttribute('data-design-language')).toBeNull();
    await expect(page.locator('[data-vfo-appearance]').first()).toHaveAttribute('data-vfo-appearance', layout === 'standard' ? 'standard' : 'sdr');
    const frequency = page.locator('.receiver-instrument [data-vfo-freq]').first();
    await expect(frequency).toHaveText('');
    const paint = await frequency.evaluate(e => {
      const read = (e: Element) => { const s = getComputedStyle(e); return [s.fontFamily, s.fontSize, s.fontWeight, s.lineHeight, s.color, s.textShadow, s.letterSpacing]; };
      return { outer: read(e), inner: read(e.querySelector('.freq')!) };
    });
    expect(paint.inner).toEqual(paint.outer);
    const measure = () => page.locator('.receiver-instrument').evaluateAll(instruments => {
      const rect = (e: Element) => e.getBoundingClientRect().toJSON();
      return instruments.map(instrument =>
        [...instrument.querySelectorAll('.vfo-tile,.vfo-role,.vfo-freq,.vfo-mode,.vfo-select')].map(rect));
    });
    const cueCount = () => page.locator('.receiver-instrument [data-vfo-stale-cue]').count();
    const unknown = await measure();
    expect(unknown.length).toBeGreaterThan(0);
    expect(await cueCount()).toBe(0);
    await info.attach('unknown-bounds', { body: JSON.stringify(unknown), contentType: 'application/json' });
    // The shared production unknown fixture remains evidence-free; recovery uses the IC fixture.
    await boot(page, layout, 1440, false, language);
    let current: Awaited<ReturnType<typeof measure>> | undefined;
    for (const [index, stateName] of ['current', 'stale', 'current'].entries()) {
      const state = fixture(true).state;
      Object.assign(state, { revision: index + 2, stateRevision: index + 2,
        freshnessRevision: index + 2, observationSeq: index + 2 });
      if (stateName === 'stale') for (const [path, field] of Object.entries(state.fieldStatus ?? {})) {
        if (!/^main\.(?:unselectedVfo\.)?(?:freqHz|mode|filter|filterNum)$/.test(path)) continue;
        Object.assign(field, { freshness: 'stale', availability: 'stale' });
      }
      await page.evaluate(state => window.dispatchEvent(new CustomEvent('geometry-state', { detail: state })), state);
      await expect(frequency).toHaveAttribute('data-display-state', stateName);
      await expect(frequency).toContainText('035');
      const boxes = await measure();
      await info.attach(`${stateName}-${index}-bounds`, { body: JSON.stringify(boxes), contentType: 'application/json' });
      if (current) expect(boxes).toEqual(current); else current = boxes;
      expect(await cueCount()).toBe(0);
      if (stateName === 'stale') {
        await page.screenshot({ path: info.outputPath('instrument-stale.png'), fullPage: true });
      }
    }
    expect(await page.evaluate(() => (window as unknown as { geometryCommands: { type: string }[] }).geometryCommands.filter(c => c.type === 'cmd'))).toEqual([]);
  });
}

// T185 — the transmit key pair wraps when its column is narrower than the pair.
// Measured in the flagship probe because it leaves `semantic/RxTxSurface.svelte`'s
// `.rx-tx-actions` row as that surface declares it, while
// `skins/desktop-v2/semantic-controls.css`, `components-v2/layout/LcdLayout.svelte`
// and `presentation/languages/fieldline/fieldline.css` each replace that row with a
// single column, where there is no line for a second button to share.
test.describe('T185 transmit key pair', () => {
  async function measurePair(page: Page) {
    const zone = page.locator('[data-zone-id="rx-tx"]').first();
    await expect(zone, 'the probe paints a transmit zone').toBeVisible();
    return zone.evaluate(element => {
      const actions = element.querySelector<HTMLElement>('.rx-tx-actions')!;
      const rect = (selector: string) =>
        element.querySelector(selector)!.getBoundingClientRect().toJSON();
      return {
        zone: element.getBoundingClientRect().toJSON(),
        actions: actions.getBoundingClientRect().toJSON(),
        key: rect('[data-testid="rx-tx-key"]'),
        unkey: rect('[data-testid="rx-tx-unkey"]'),
        gap: Number.parseFloat(getComputedStyle(actions).columnGap),
      };
    });
  }

  type Box = { left: number; right: number };
  const contained = (box: Box, zone: Box) => box.left >= zone.left - 1 && box.right <= zone.right + 1;

  test('stacks when its column is narrower than the pair', async ({ page }, info) => {
    // `layout` is the workspace value; `qaLayout` is what actually selects the skin.
    // The probe's manifest declares only the two dual-receiver topology classes
    // and `resolveSkinId` refuses the preference outside them (T198), so both
    // cases boot the two-receiver catalog fixture: on the single-receiver
    // default the probe never mounts and its transmit zone never appears.
    await boot(page, 'standard', 1440, true, 'studioline', false, 'topology-2-main-sub',
      { qaLayout: 'flagship-probe' });
    // Both cases set the rail column they measure in, rather than inheriting
    // whatever the skin declares: the two custom properties its grid templates
    // size a rail track from are the `minmax()` floor and its width, and BOTH
    // have to be pinned or the one left alone decides the track. 200px is
    // narrower than the pair, which is the column this case needs.
    // `!important` because the skin's own declarations are Svelte-scoped, and
    // a plain `.flagship-probe` selector loses to that class.
    await page.addStyleTag({ content: '.flagship-probe { --flagship-probe-rail-floor: 200px !important;'
      + ' --flagship-probe-rail-width: 200px !important; }' });
    const geometry = await measurePair(page);
    await info.attach('narrow', { body: JSON.stringify(geometry), contentType: 'application/json' });
    expect(geometry.unkey.top, 'the unkey button starts below the key button')
      .toBeGreaterThan(geometry.key.bottom - 1);
    expect(contained(geometry.key, geometry.zone), 'the key stays inside its column').toBe(true);
    expect(contained(geometry.unkey, geometry.zone), 'the unkey stays inside its column').toBe(true);
    // With each button on its own line, the widths measured are the pair's own,
    // and their sum exceeds the line the two were given.
    expect(geometry.key.width + geometry.gap + geometry.unkey.width,
      'the column under test is narrower than the pair').toBeGreaterThan(geometry.actions.width);
  });

  test('stays on one line when its column is wider than the pair', async ({ page }, info) => {
    await boot(page, 'standard', 1440, true, 'studioline', false, 'topology-2-main-sub',
      { qaLayout: 'flagship-probe' });
    // The mirror of the case above: 400px is wider than the pair. The skin's
    // own rail is one key wide, so this column has to be set here too.
    await page.addStyleTag({ content: '.flagship-probe { --flagship-probe-rail-floor: 400px !important;'
      + ' --flagship-probe-rail-width: 400px !important; }' });
    const geometry = await measurePair(page);
    await info.attach('wide', { body: JSON.stringify(geometry), contentType: 'application/json' });
    expect(geometry.key.width + geometry.gap + geometry.unkey.width,
      'the column under test is wider than the pair').toBeLessThanOrEqual(geometry.actions.width);
    expect(geometry.unkey.top, 'both buttons share one line').toBe(geometry.key.top);
    expect(contained(geometry.key, geometry.zone), 'the key stays inside its column').toBe(true);
    expect(contained(geometry.unkey, geometry.zone), 'the unkey stays inside its column').toBe(true);
  });
});


// MOR-2545 PR3 round 4 (owner style B "raised keys"): the row's keys are
// the Standard-face command family, so every item is NARROWER (10px/400
// type, family padding) and the bands are re-derived from the round-4
// MEASURED widths (full row 753.3 px; see the derivation comment in
// src/components/spectrum/scope-capsule.css). The suite boots the
// dual-receiver catalog topology with a hardware-scope stamp, checks the
// hit target at every visible control's centre (row AND open More panel),
// and clicks the STEP arrows both ways. Below 641 px of viewport the app
// IS the mobile face (no hosted row exists), so 641 is the narrowest width
// tested; LCD/mobile faces render the unhosted flat grammar (pinned in
// jsdom, not here).
test.describe('MOR-2545 PR3: the hosted scope row hides by band and never overlaps', () => {
  /** Band literals mirror scope-capsule.css (quick hides first, mode last). */
  const BANDS: readonly (readonly [string, number])[] = [
    ['quick', 761], ['receiver', 686], ['hold', 609], ['ref', 567],
    ['span', 447], ['step', 320], ['mode', 186],
  ];
  const ROW_CONTROL_SELECTOR: Record<string, string> = {
    quick: '[data-testid="toolbar-quick-keys"]',
    receiver: '[data-testid="scope-receiver"]',
    hold: '[data-testid="scope-hold"]',
    ref: '[data-testid="scope-ref"]',
    span: '[data-testid="scope-span"]',
    step: '[data-testid="toolbar-row-step"]',
    mode: '[data-testid="scope-mode-row"]',
  };
  /** The More copy that must show while its row control hides. MODE's row
   *  is permanent (it carries CTR/FIX whether or not the row capsule
   *  hides). The quick keys have no band copy — the More screen group
   *  renders AVG/PEAK at every width. */
  const MORE_COPY_SELECTOR: Record<string, string> = {
    receiver: '[data-testid="scope-overflow-receiver"]',
    hold: '[data-testid="scope-overflow-hold"]',
    ref: '[data-testid="scope-overflow-ref"]',
    span: '[data-testid="scope-overflow-span"]',
    step: '[data-testid="scope-more-step"]',
    mode: '[data-testid="scope-mode"]',
  };

  /** Round-3 fixture repair (round-2 finding 2): the catalog topology
   *  carries no scope fact group, so stamp a hardware scope with observed
   *  scopeControls — the hosted row renders only then. */
  const hostedScopePatch = (state: ServerState, caps: Capabilities) => {
    caps.scope = true;
    caps.scopeSource = 'hardware';
    state.scopeControls = { receiver: 0, dual: false, mode: 0, span: 1, edge: 1,
      speed: 0, refDb: 0, hold: false, duringTx: true, centerType: 2,
      vbwNarrow: false, rbw: 0,
      fixedEdge: { rangeIndex: 1, edge: 1, startHz: 500000, endHz: 1500000 } };
    const observed = (storePath: string): FieldStatusPublic => ({ storePath,
      observed: true, freshness: 'fresh', availability: 'available', lastObservedMonotonic: 0 });
    state.fieldStatus = { ...state.fieldStatus, scopeControls: observed('scopeControls'),
      ...Object.fromEntries(Object.keys(state.scopeControls)
        .map((key) => [`scopeControls.${key}`, observed(`scopeControls.${key}`)])) };
  };

  /** boot()'s shell wait assumes viewports ≤640 mean the mobile layout;
   *  sdr-test stays a desktop layout at any width, so boot wide and resize. */
  async function bootHosted(page: Page, layout: 'standard' | 'sdr-test', width: number,
    locale: 'en-US' | 'ja-JP') {
    const bootWidth = Math.max(width, 641);
    await boot(page, layout, bootWidth, true, 'studioline', false, 'topology-2-main-sub',
      { height: 900, locale, patch: hostedScopePatch });
    if (bootWidth !== width) {
      await page.setViewportSize({ width, height: 900 });
      await page.evaluate(() => new Promise(resolve =>
        requestAnimationFrame(() => requestAnimationFrame(resolve))));
    }
  }

  /** Every VISIBLE button/select under the root must be the hit target at
   *  its own centre (or contain it) — the check that catches the collapsed
   *  STEP cycler drawn across the ‹ › arrows (round-3 finding 1). */
  async function occlusionOffenders(page: Page, rootSelector: string): Promise<string[]> {
    return page.evaluate((root) => {
      const name = (e: Element) =>
        e.getAttribute('aria-label') ?? e.getAttribute('data-testid') ?? e.textContent?.trim() ?? e.tagName;
      const offenders: string[] = [];
      for (const el of document.querySelectorAll(`${root} button, ${root} select`)) {
        const style = getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden') continue;
        // A control inside a collapsed More section is not visible.
        if (el.closest('details:not([open])')) continue;
        // The More panel can be taller than the viewport: bring the control
        // into view first (a no-op for the always-visible row controls).
        el.scrollIntoView({ block: 'nearest' });
        const box = el.getBoundingClientRect();
        if (box.width === 0 || box.height === 0) continue;
        const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
        if (hit !== el && !el.contains(hit)) {
          offenders.push(`${name(el)} <- ${hit ? name(hit) : 'no element'}`);
        }
      }
      return offenders;
    }, rootSelector);
  }

  /** '500Hz' → 500, '1kHz' → 1000 — for step-direction assertions. */
  function stepHz(label: string): number {
    const match = label.trim().match(/^(\d+(?:\.\d+)?)\s*(Hz|kHz|MHz)$/);
    if (!match) throw new Error(`unparsed step label: ${label}`);
    const unit = { Hz: 1, kHz: 1_000, MHz: 1_000_000 } as const;
    return Number(match[1]) * unit[match[2] as keyof typeof unit];
  }

  /** Click the centres of ‹ and › and assert the step moves down, then up.
   *  locator.click() aims at the element's centre and fails when another
   *  element is the hit target there — the round-2 defect (the collapsed
   *  cycler covering ‹'s centre, so the step went UP) cannot pass this. */
  async function expectStepArrows(stepper: Locator) {
    const value = stepper.locator('.scope-step-value');
    const before = stepHz((await value.textContent()) ?? '');
    await stepper.getByLabel('Decrease tuning step').click();
    await expect.poll(async () => stepHz((await value.textContent()) ?? ''),
      { message: '‹ lowers the step' }).toBeLessThan(before);
    const lowered = stepHz((await value.textContent()) ?? '');
    await stepper.getByLabel('Increase tuning step').click();
    await expect.poll(async () => stepHz((await value.textContent()) ?? ''),
      { message: '› raises the step' }).toBeGreaterThan(lowered);
  }

  test('the row STEP arrows move the step down and up', async ({ page }) => {
    await bootHosted(page, 'standard', 1920, 'en-US');
    await expectStepArrows(page.getByTestId('toolbar-row-step'));
    await page.getByTestId('scope-more').click();
    await page.getByTestId('scope-more-section-tuning').locator('summary').click();
    await expect(page.getByTestId('scope-more-step')).toBeHidden();
  });

  test('the More STEP copy arrows move the step down and up', async ({ page }) => {
    await bootHosted(page, 'sdr-test', 700, 'en-US');
    // At this width the container is under the step band (320 px on the
    // round-4 head; the sdr-test 700 container measured 196.5): the row's
    // STEP hides and its More copy (the toolbar's `.toolbar-step-copy`)
    // shows.
    await expect(page.getByTestId('toolbar-row-step')).toBeHidden();
    await page.getByTestId('scope-more').click();
    await page.getByTestId('scope-more-section-tuning').locator('summary').click();
    const copy = page.getByTestId('scope-more-step');
    await expect(copy).toBeVisible();
    await expectStepArrows(copy);
  });

  const CASES: readonly { layout: 'standard' | 'sdr-test'; width: number; locale: 'en-US' | 'ja-JP' }[] = [
    ...[1920, 1440, 1280, 1024].map(width => ({ layout: 'standard' as const, width, locale: 'en-US' as const })),
    // sdr-test 700 and 641 are the round-3 narrow cases: 700 put MORE
    // outside the row on the round-2 head; 641 is the narrowest desktop
    // viewport (below it the app is the mobile face, no hosted row).
    ...[900, 800, 700, 641].map(width => ({ layout: 'sdr-test' as const, width, locale: 'en-US' as const })),
    // The widest MORE label (その他 ▾, 56.0 px measured) must not break the row.
    { layout: 'standard', width: 1280, locale: 'ja-JP' },
  ];

  for (const { layout, width, locale } of CASES) {
    test(`hosted ${layout} ${width}${locale === 'ja-JP' ? ' ja-JP' : ''}: band hides, nothing overlaps`, async ({ page }, info) => {
      await bootHosted(page, layout, width, locale);
      const toolbar = page.locator('.spectrum-toolbar.hosted').first();
      await expect(toolbar).toBeVisible();
      const snapshot = await page.evaluate((selectors) => {
        const toolbar = document.querySelector('.spectrum-toolbar.hosted')!;
        const surface = document.querySelector('.scope-controls-surface')!;
        const row = document.querySelector('[data-testid="scope-controls-row"]')!;
        const rect = (e: Element) => {
          const b = e.getBoundingClientRect();
          return { x: b.x, y: b.y, width: b.width, height: b.height, right: b.right, bottom: b.bottom };
        };
        const controls = Object.fromEntries(Object.entries(selectors).map(([key, selector]) => {
          const element = row.querySelector(selector);
          if (!element) return [key, null];
          const style = getComputedStyle(element);
          const hidden = style.display === 'none' || element.getBoundingClientRect().width === 0;
          return [key, { hidden, rect: rect(element) }];
        }));
        const visibleChildren = [...row.children].filter((child) => {
          const style = getComputedStyle(child);
          return style.display !== 'none' && style.visibility !== 'hidden'
            && child.getBoundingClientRect().width > 0;
        }).map((child) => ({
          name: child.getAttribute('data-testid') ?? child.getAttribute('data-overflow') ?? child.className,
          rect: rect(child),
        }));
        const overlaps: { a: string; b: string }[] = [];
        for (let i = 0; i < visibleChildren.length; i++) {
          for (let j = i + 1; j < visibleChildren.length; j++) {
            const a = visibleChildren[i]!.rect, b = visibleChildren[j]!.rect;
            const overlapX = Math.min(a.right, b.right) - Math.max(a.x, b.x);
            const overlapY = Math.min(a.bottom, b.bottom) - Math.max(a.y, b.y);
            if (overlapX > 1 && overlapY > 1) {
              overlaps.push({ a: visibleChildren[i]!.name, b: visibleChildren[j]!.name });
            }
          }
        }
        const stripPeers = [
          toolbar.querySelector('.semantic-scope-controls-host'),
          toolbar.querySelector('[data-testid="toolbar-scope-status"]'),
          toolbar.querySelector('button.icon-btn'),
        ].filter((e): e is Element => e !== null && getComputedStyle(e).display !== 'none'
          && e.getBoundingClientRect().width > 0)
          .map((e) => ({ name: e.className || e.tagName, rect: rect(e) }));
        for (let i = 0; i < stripPeers.length; i++) {
          for (let j = i + 1; j < stripPeers.length; j++) {
            const a = stripPeers[i]!.rect, b = stripPeers[j]!.rect;
            const overlapX = Math.min(a.right, b.right) - Math.max(a.x, b.x);
            const overlapY = Math.min(a.bottom, b.bottom) - Math.max(a.y, b.y);
            if (overlapX > 1 && overlapY > 1) {
              overlaps.push({ a: stripPeers[i]!.name, b: stripPeers[j]!.name });
            }
          }
        }
        return {
          containerWidth: surface.getBoundingClientRect().width,
          toolbar: rect(toolbar),
          row: rect(row),
          controls,
          visibleChildren,
          overlaps,
          toolbarScrolls: toolbar.scrollWidth > toolbar.clientWidth + 1,
        };
      }, ROW_CONTROL_SELECTOR);
      await info.attach('hosted-row', { body: JSON.stringify(snapshot), contentType: 'application/json' });

      // Which controls are hidden must follow the bands and the MEASURED
      // container width: key hides iff containerWidth ≤ its band.
      const expectedHidden = new Set(BANDS
        .filter(([, band]) => snapshot.containerWidth <= band + 0.5)
        .map(([key]) => key));
      for (const [key] of BANDS) {
        const control = snapshot.controls[key]!;
        expect(control, `${key} is rendered in the hosted row`).not.toBeNull();
        expect.soft(control.hidden, `${key} hidden=${expectedHidden.has(key)} at container ${snapshot.containerWidth}px`)
          .toBe(expectedHidden.has(key));
      }
      // At 1920 the strip carries measured dead space, so the FULL row
      // shows there. Narrower viewports are pinned by the
      // measured-container predicates above, not viewport arithmetic —
      // the Standard 1280 container is ~802 px, so the quick keys
      // correctly move into More there if the full row cannot fit.
      if (layout === 'standard' && width === 1920) {
        expect.soft([...expectedHidden], 'the full row shows at 1920').toEqual([]);
      }
      // MORE, BANDS and ⛶ never hide. CTR|FIX hides below the mode band;
      // its choice stays reachable from More's permanent MODE row (below).
      await expect(page.getByTestId('scope-more')).toBeVisible();
      await expect(page.locator('.spectrum-toolbar.hosted button.scope-flat-key', { hasText: 'BANDS' })).toBeVisible();
      await expect(toolbar.locator('button.icon-btn')).toBeVisible();
      if (!expectedHidden.has('mode')) {
        await expect(page.getByTestId('scope-mode-row')).toBeVisible();
      }

      // Hit-target occlusion: every visible row control is the element (or
      // an ancestor of the element) at its own centre.
      expect.soft(await occlusionOffenders(page, '.spectrum-toolbar.hosted'),
        'every visible row control is the hit at its own centre').toEqual([]);

      // The More panel: every band-hidden row control keeps a VISIBLE copy
      // (MODE's row is permanent), every band-shown control's overflow copy
      // stays hidden, and no visible panel control is occluded either.
      await page.getByTestId('scope-more').click();
      const panel = page.getByTestId('scope-more-panel');
      await expect(panel).toBeVisible();
      await panel.getByTestId('scope-more-section-tuning').locator('summary').click();
      const waterfall = panel.getByTestId('scope-more-section-waterfall');
      if (await waterfall.getByTestId('scope-overflow-ref').count()) {
        await waterfall.locator('summary').click();
      }
      for (const [key] of BANDS) {
        const copySelector = MORE_COPY_SELECTOR[key];
        if (!copySelector) continue;
        const copy = panel.locator(copySelector).first();
        if (key === 'mode' || expectedHidden.has(key)) {
          await expect.soft(copy, `${key} copy shows in More`).toBeVisible();
        } else {
          await expect.soft(copy, `${key} copy hides while the row shows it`).toBeHidden();
        }
      }
      expect.soft(await occlusionOffenders(page, '[data-testid="scope-more-panel"]'),
        'every visible More control is the hit at its own centre').toEqual([]);
      await page.keyboard.press('Escape');
      await expect(panel).toBeHidden();

      // Geometry: every visible row child inside the row and the toolbar,
      // no overlaps anywhere on the strip, the toolbar does not scroll.
      expect.soft(snapshot.overlaps, 'no two visible controls overlap').toEqual([]);
      expect.soft(snapshot.toolbarScrolls, 'the toolbar does not scroll horizontally').toBe(false);
      for (const child of snapshot.visibleChildren) {
        expect.soft(child.rect.x >= snapshot.row.x - 1
          && child.rect.right <= snapshot.row.right + 1
          && child.rect.y >= snapshot.row.y - 1
          && child.rect.bottom <= snapshot.row.bottom + 1,
          `row child ${child.name} stays inside the row`).toBe(true);
      }
      expect.soft(snapshot.row.right <= snapshot.toolbar.right + 1, 'the row ends inside the toolbar').toBe(true);
      expect.soft(snapshot.row.x >= snapshot.toolbar.x - 1, 'the row starts inside the toolbar').toBe(true);
      const screenshot = info.outputPath(`hosted-row-${layout}-${width}${locale === 'ja-JP' ? '-ja' : ''}.png`);
      await page.screenshot({ path: screenshot, fullPage: true });
      await info.attach('screenshot', { path: screenshot, contentType: 'image/png' });
    });
  }
});

// MOR-2673: the unread mode is an empty reserved slot, so the amber LCD
// mode box keeps one width in every state — a real browser width comparison
// between the unread and the read mount (jsdom has no layout; the component
// suites pin the reserving rule and the caps-less first frame structurally
// instead). The state contract carries an unread mode as `null`
// (`stringOrNull`, radio.svelte.ts) — deleting the key would fail
// `isValidServerState`, drop the full envelope, and leave the app without
// capabilities at all.
for (const layout of ['lcd-cockpit', 'lcd-scope'] as const) {
  test(`${layout} keeps one mode-box width between unread and read (MOR-2673)`, async ({ page }) => {
    await boot(page, layout, 1440, true);
    const readBox = await page.locator('.lcd-frame .vfo-mode-box').first().boundingBox();
    expect(readBox, `${layout} renders a mode box`).not.toBeNull();

    await boot(page, layout, 1440, true, 'studioline', false, undefined, {
      patch: (state) => {
        (state.main as { mode?: string | null }).mode = null;
      },
    });
    const unreadBox = await page.locator('.lcd-frame .vfo-mode-box').first().boundingBox();
    expect(unreadBox, `${layout} keeps the mode box for an unread mode`).not.toBeNull();
    expect(unreadBox!.width, `${layout} mode box width does not move when the mode arrives`)
      .toBeCloseTo(readBox!.width, 1);
  });
}

/**
 * MOR-6159 — the desktop window's controls explain themselves on hover.
 *
 * `lib/__tests__/tooltip-coverage.source.test.ts` reads the sources: it can
 * tell that a control has a title, not what the operator reads. This file
 * renders the panels and pins the text: every control has one, it says what
 * the control does with its shortcut after it, and a control that cannot be
 * used keeps that explanation and adds the reason.
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { flushSync, mount, unmount, type Component } from 'svelte';
import { getLocale, setLocale } from '$lib/i18n';
import { controlTooltip } from '$lib/i18n/control-tooltip';
import enUS from '$lib/i18n/locales/en-US.json' with { type: 'json' };
import jaJP from '$lib/i18n/locales/ja-JP.json' with { type: 'json' };
import ruRU from '$lib/i18n/locales/ru-RU.json' with { type: 'json' };
import {
  topologyFixtures, withAntenna, withCwKeyer, withDsp, withFilterPassband, withModeFilter,
  withRitXit, withScan, withTxAux,
} from '../fixtures/topologies';
import type { TxAuthoritySnapshot } from '../rx-tx-surface';
import RxTxSurface from '../RxTxSurface.svelte';
import AntennaFixture from './fixtures/AntennaInstrumentHostFixture.svelte';
import CwFixture from './fixtures/CwKeyerInstrumentHostFixture.svelte';
import DspFixture from './fixtures/DspScalarHostFixture.svelte';
import FilterFixture from './fixtures/FilterInstrumentHostFixture.svelte';
import RitXitFixture from './fixtures/RitXitScanInstrumentHostFixture.svelte';
import TxAuxFixture from './fixtures/TxAuxScalarHostFixture.svelte';

const RECEIVING: TxAuthoritySnapshot = {
  phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none', fault: null,
};
const base = topologyFixtures['1/single'];
const filterView = withFilterPassband(withModeFilter(base));

/** Panel, props and the test ids of a few controls it must be showing. */
const PANELS: ReadonlyArray<readonly [string, unknown, Record<string, unknown>, readonly string[]]> = [
  ['antenna', AntennaFixture, { view: withAntenna(base), tx: RECEIVING },
    ['antenna-port-1', 'antenna-port-2', 'antenna-rx-toggle']],
  ['CW', CwFixture, { view: withCwKeyer(base), presentation: 'grouped', autoTuneAvailable: true },
    ['cw-keyer-auto-tune', 'cw-keyer-reverse-paddle']],
  ['DSP', DspFixture, { view: withDsp(base), presentation: 'grouped' },
    ['dsp-nrActive', 'dsp-nbActive', 'dsp-nbLevel']],
  ['filter', FilterFixture, { view: filterView, presentation: 'grouped', renderSurface: true },
    ['filter-select-1', 'filter-shape-0', 'filter-pbt-reset']],
  ['mode', FilterFixture, { view: filterView, presentation: 'standard' }, ['standard-mode-USB']],
  ['RIT, XIT and scan', RitXitFixture, { view: withScan(withRitXit(base)), presentation: 'grouped' },
    ['ritxit-rit-toggle', 'ritxit-xit-toggle', 'ritxit-clear', 'scan-toggle']],
  ['TX', RxTxSurface, { view: base, tx: RECEIVING, standard: true, onRequestKey() {}, onRequestUnkey() {} },
    ['rx-tx-key', 'rx-tx-unkey']],
  ['TX levels', TxAuxFixture, { view: withTxAux(base), tx: RECEIVING, presentation: 'grouped' },
    ['tx-aux-atu', 'tx-aux-atu-tune', 'tx-aux-vox', 'tx-aux-compressor', 'tx-aux-monitor', 'tx-aux-rfPower']],
];

const locale = getLocale();
let target: HTMLDivElement;
let component: Record<string, unknown> | undefined;
beforeEach(() => { target = document.createElement('div'); document.body.appendChild(target); });
afterEach(() => {
  if (component) unmount(component);
  component = undefined;
  target.remove();
  setLocale(locale);
});

function show(panel: unknown, props: Record<string, unknown>): void {
  component = mount(panel as Component<Record<string, unknown>>, { target, props });
  flushSync();
}
const hoverText = (element: Element): string =>
  element.closest('[title]')?.getAttribute('title')?.trim() ?? '';
const named = (id: string): HTMLElement => {
  const element = target.querySelector<HTMLElement>(`[data-testid="${id}"]`);
  if (element === null) throw new Error(`${id} is not rendered`);
  return element.matches('button, select, input') ? element
    : element.querySelector<HTMLElement>('button, select, input, [role="slider"]') ?? element;
};

describe('desktop control tooltips', () => {
  it.each(PANELS)('explains every control of the %s panel', (_name, panel, props, ids) => {
    show(panel, props);
    for (const id of ids) expect(hoverText(named(id)), id).not.toBe('');
    const silent = [...target.querySelectorAll('button, select, input, [role="slider"]')]
      .filter((control) => hoverText(control) === '')
      .map((control) => control.outerHTML.slice(0, 160));
    expect(silent).toEqual([]);
  });

  it('shows the interface language', () => {
    setLocale('ru-RU');
    show(RitXitFixture, { view: withRitXit(base), presentation: 'grouped' });
    expect(hoverText(named('ritxit-rit-toggle')))
      .toContain(ruRU['core.tooltips.desktop.ritToggle']);
  });

  it('keeps the explanation of a control that cannot be used and adds why', () => {
    const view = withRitXit(base);
    show(RitXitFixture, { presentation: 'grouped', view: {
      ...view, ritXit: { ...view.ritXit!, ritActive: {
        reading: { status: 'unknown' }, availability: { structural: true, operational: true },
      } },
    } });
    expect(named('ritxit-rit-toggle').hasAttribute('disabled')).toBe(true);
    expect(hoverText(named('ritxit-rit-toggle'))).toBe(
      `${enUS['core.tooltips.desktop.ritToggle']}\n${enUS['core.disabledReason.unobserved']}`);
  });

  it('puts the shortcut after the text and the reason on its own line', () => {
    const text = enUS['core.tooltips.desktop.preamp'];
    expect(controlTooltip('preamp')).toBe(text);
    expect(controlTooltip('preamp', null, 'p')).toBe(`${text} (p)`);
    expect(controlTooltip('preamp', 'Not yet observed', 'p')).toBe(`${text} (p)\nNot yet observed`);
  });

  it('is translated: no Russian or Japanese text repeats the English one', () => {
    const keys = Object.keys(enUS).filter((key) => key.startsWith('core.tooltips.desktop.'));
    expect(keys.length).toBeGreaterThan(0);
    const texts = (catalog: object) => catalog as Record<string, unknown>;
    for (const catalog of [texts(ruRU), texts(jaJP)]) {
      expect(keys.filter((key) => !catalog[key] || catalog[key] === texts(enUS)[key])).toEqual([]);
    }
  });
});

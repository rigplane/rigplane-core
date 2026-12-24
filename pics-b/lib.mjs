import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
export const REPO = process.env.REPO; export const OUT = process.env.OUT;
const { chromium } = createRequire(REPO + '/frontend/package.json')('@playwright/test');
export const sleep = (ms) => new Promise(r => setTimeout(r, ms));
export const ALLF = ['name','frequency','mode','filter','dataMode','duplex','offset','toneMode','tone','tsql','dtcs','split'];
const E = (group, channel, name, mhz, mode, o = {}) => ({ group, channel, empty: false, status: 'stored', name, frequencyHz: Math.round(mhz * 1e6), mode, dataMode: false, duplex: 'simplex', offsetHz: 0, toneMode: 'off', toneCentiHz: 8850, tsqlCentiHz: 8850, dtcsCode: 23, filter: 1, dtcsPolarity: 0, split: false, txBlock: null, ...o });
const rp = (t, kHz) => ({ toneMode: 'tone', toneCentiHz: Math.round(t * 100), duplex: kHz < 0 ? 'minus' : 'plus', offsetHz: Math.abs(kHz) * 1000 });
const sq = (t, kHz) => ({ toneMode: 'tsql', tsqlCentiHz: Math.round(t * 100), ...(kHz ? { duplex: kHz < 0 ? 'minus' : 'plus', offsetHz: Math.abs(kHz) * 1000 } : {}) });
const bad = (group, channel) => ({ group, channel, empty: false, status: 'unreadable' });
export const BOOK = [
 E(0,1,'Pine Ridge',145.25,'FM',rp(100,-600)),E(0,2,'River Club',146.52,'FM'),E(0,3,'West Relay',444.825,'FM',rp(88.5,5000)),E(0,4,'Bayview',146.88,'FM',rp(123,-600)),
 E(0,5,'Lake Ferry',146.475,'FM'),E(0,6,'South Hill',147.24,'FM',rp(77,600)),E(0,7,'Harbour Net',146.55,'FM'),E(0,8,'Mill Creek',442.75,'FM',rp(103.5,5000)),bad(0,9),
 E(0,10,'East Gate',145.13,'FM',rp(94.8,-600)),E(0,11,'Town Hall',146.46,'FM'),E(0,12,'Lighthouse',444.1,'FM',rp(100,5000)),E(0,13,'Westport ARES',147.03,'FM',rp(141.3,600)),
 E(0,14,'Hillcrest',145.43,'FM',rp(127.3,-600)),E(0,15,'Beacon Hill',446,'FM'),E(0,16,'Old Station',146.94,'FM',rp(136.5,-600)),
 E(1,0,'Summit',145.35,'FM',rp(110.9,-600)),E(1,1,'Eagle Pass',146.7,'FM',rp(85.4,-600)),E(1,2,'High Meadow',443.3,'FM',sq(123,5000)),E(1,4,'Stone Tower',147.36,'FM',rp(91.5,600)),
 E(1,5,'Fire Lookout',146.82,'FM',sq(107.2,-600)),E(1,6,'Ski Patrol',446.1,'FM',sq(67)),E(1,7,'Timberline',444.55,'FM',rp(118.8,5000)),E(1,8,'Upper Lake',146.58,'FM'),E(1,9,'Pass Net',145.47,'FM',rp(74.4,-600)),
 E(2,0,'Harbor Master',145.15,'FM',rp(100,-600)),E(2,1,'Point Light',146.61,'FM',rp(131.8,-600)),E(2,2,'Ferry Dock',446.5,'FM'),E(2,4,'Marina',147.12,'FM',rp(88.5,600)),
 E(2,5,'Sound Net',443.65,'FM',sq(141.3,5000)),E(2,6,'Breakwater',146.445,'FM'),E(2,7,'Cape Relay',147.315,'FM',rp(203.5,600)),E(2,8,'Coast Watch',145.49,'FM',{toneMode:'dtcs',dtcsCode:23,duplex:'minus',offsetHz:600000}),
 E(3,0,'City Center',442.05,'FM',rp(114.8,5000)),E(3,1,'Airport',446.05,'FM'),E(3,2,'University',443.475,'FM',rp(167.9,5000)),E(3,4,'North Metro',444.95,'FM',sq(94.8,5000)),E(3,5,'Transit',146.43,'FM'),E(3,6,'Metro ARES',147.18,'FM',rp(151.4,600)),E(3,7,'Riverside',145.21,'FM',rp(97.4,-600)),
 E(4,0,'FD 80 CW',3.54,'CW'),E(4,1,'FD 80 SSB',3.85,'LSB'),E(4,2,'FD 40 CW',7.04,'CW'),E(4,4,'FD 40 SSB',7.23,'LSB'),E(4,5,'FD 20 CW',14.045,'CW'),E(4,6,'FD 20 SSB',14.265,'USB'),E(4,7,'FD 15 SSB',21.345,'USB'),E(4,8,'FD 6 SSB',50.135,'USB'),E(4,9,'FD 10 SSB',28.45,'USB'),
 E(5,0,'80m Morning Net',3.92,'LSB'),E(5,1,'40m Traffic Net',7.268,'LSB'),E(5,2,'20m Maritime',14.3,'USB'),E(5,4,'FT8 40',7.074,'USB',{dataMode:true}),E(5,5,'FT8 20',14.074,'USB',{dataMode:true}),E(5,6,'WWV 10',10,'AM'),
 E(5,7,'17m Chat',18.13,'USB'),E(5,8,'15m Net',21.36,'USB'),E(5,9,'10m Beacon',28.2,'CW'),E(5,10,'10m Local',28.4,'USB'),E(5,11,'6m Calling',50.125,'USB'),E(5,12,'10m FM',29.6,'FM')];
// Same number 3 in two more groups, for the wrong-mark check; group 42 for the priority check.
export const DUP = [...BOOK, E(2,3,'Dup Coast',145.77,'FM'), E(42,7,'Far Group',145.99,'FM')];
export function pageFor(book, spec, q) {
  const group = q.has('group') ? +q.get('group') : spec.groups[0];
  const start = q.has('start') ? +q.get('start') : spec.channels[0]; const count = +(q.get('count') ?? 25);
  const entries = [];
  for (let c = start; c <= Math.min(spec.channels[1], start + count - 1); c++) entries.push(book.find(e => e.group === group && e.channel === c) ?? { group, channel: c, empty: true, status: 'empty' });
  return { addressing: spec.addressing, group, groups: { first: spec.groups[0], last: spec.groups[1] }, channels: { first: spec.channels[0], last: spec.channels[1] }, recall: spec.recall ?? true, fields: spec.fields ?? ALLF, entries };
}
export const S705 = { addressing: 'group_channel', groups: [0, 99], channels: [0, 99] };
export function serve(model, port, channels, extra = {}) {
  const env = { ...process.env, PYTHONPATH: REPO + '/src', ...extra };
  if (channels) { const f = `${OUT}/ch-${port}.json`; fs.writeFileSync(f, JSON.stringify(channels.filter(e => e.status === 'stored').map(e => [e.group, e.channel, e.frequencyHz, e.mode]))); env.CHANNELS = f; }
  const p = spawn(REPO + '/.venv/bin/python', [new URL('./fake.py', import.meta.url).pathname, REPO, '--port', String(port), '--model', model], { env, stdio: ['ignore', 'pipe', 'pipe'] });
  let log = ''; p.stdout.on('data', d => log += d); p.stderr.on('data', d => log += d);
  return { pid: p.pid, log: () => log, stop: () => new Promise(r => { if (p.exitCode !== null) return r(); p.on('exit', r); p.kill('SIGKILL'); }),
    ready: async () => { for (let i = 0; i < 200; i++) { if (p.exitCode !== null) throw new Error('fake died ' + log.slice(-1500)); try { if ((await fetch(`http://127.0.0.1:${port}/api/v1/state`)).ok) return; } catch {} await sleep(150); } throw new Error('fake not ready ' + log.slice(-1500)); } };
}
export const launch = () => chromium.launch({ headless: true, args: ['--mute-audio', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--mute-audio'] });
export async function open(browser, port, { w = 1200, h = 900, theme = 'default', locale = 'ru-RU', book, spec, delay = 0, fail, local, phone = false } = {}) {
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, locale, ...(phone ? { hasTouch: true, isMobile: true, deviceScaleFactor: 2 } : {}) });
  const page = await ctx.newPage(); const reqs = []; const ctl = { delay, fail, book };
  const errors = []; page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(({ theme, locale, local }) => {
    localStorage.setItem('rigplane:workspace', JSON.stringify({ version: 2, theme }));
    localStorage.setItem('rigplane:theme', theme); localStorage.setItem('rigplane:theme-user-choice', theme);
    localStorage.setItem('rigplane.i18n.locale', locale);
    if (local) localStorage.setItem('rigplane:memory-channels', JSON.stringify(local));
    window.__cmd = []; const s = WebSocket.prototype.send;
    WebSocket.prototype.send = function (d) { if (typeof d === 'string') { try { const j = JSON.parse(d); if (j.type === 'cmd' || j.type === 'command') window.__cmd.push([j.name, j.params]); } catch {} } return s.call(this, d); };
  }, { theme, locale, local });
  if (spec) await page.route('**/api/v1/memories*', async r => {
    const q = new URL(r.request().url()).searchParams; reqs.push(`${q.get('group') ?? '-'}:${q.get('start') ?? '-'}`);
    if (ctl.delay) await sleep(ctl.delay);
    const f = ctl.fail?.(q, reqs.length);
    try { if (f) await r.fulfill({ status: f, json: { error: 'x' } }); else await r.fulfill({ json: pageFor(ctl.book, spec, q) }); } catch {}
  });
  await page.goto(`http://127.0.0.1:${port}/?ui=v2`, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(2500);
  const api = { ctx, page, reqs, ctl, errors, cmds: () => page.evaluate(() => window.__cmd), clear: () => page.evaluate(() => { window.__cmd.length = 0; }),
    mem: async () => { if (phone || w < 640) { await page.locator('.m-chip-bar button', { hasText: /Память|Memory/i }).first().click({ timeout: 8000 }); } else { await page.getByTestId('memory-open').first().click({ timeout: 8000 }); } await page.getByTestId('memory-window').waitFor({ timeout: 8000 }); },
    idle: async () => { for (let i = 0; i < 300; i++) { if (!(await page.getByTestId('mw-progress').count())) return; await sleep(100); } throw new Error('still reading'); },
    foot: () => page.locator('.mw-footer').innerText(), body: () => page.locator('.mw-content').innerText().then(t => t.slice(0, 260)),
    rx: () => page.locator('.is-observed').evaluateAll(n => n.map(x => x.dataset.testid)), focus: () => page.evaluate(() => { const a = document.activeElement; return a.tagName + ':' + (a.dataset?.testid ?? a.closest?.('[data-testid]')?.dataset.testid ?? '') + ':' + (a.getAttribute('aria-label') ?? '').slice(0, 45); }),
    shot: (n) => page.screenshot({ path: `${OUT}/${n}.png` }) };
  return api;
}
export const L = (...a) => console.log(...a.map(x => typeof x === 'string' ? x : JSON.stringify(x)));

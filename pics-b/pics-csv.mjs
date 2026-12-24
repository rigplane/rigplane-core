// Pictures of the CSV screens: the built app against a simulated radio, desktop size.
import * as X from './lib.mjs';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
const { L, REPO, OUT, BOOK, S705, sleep } = X;
fs.mkdirSync(OUT, { recursive: true });
let port = 28000;
function serve() {
  const at = (port += 1);
  const p = spawn(REPO + '/.venv/bin/python', [new URL('./fake.py', import.meta.url).pathname, REPO, '--port', String(at), '--model', 'IC-705', '--freq', '14074000'], { cwd: REPO, env: { ...process.env, PYTHONPATH: REPO + '/src' }, stdio: ['ignore', 'pipe', 'pipe'] });
  let log = '';
  p.stdout.on('data', (d) => { log += d; });
  p.stderr.on('data', (d) => { log += d; });
  return {
    port: at,
    stop: () => new Promise((r) => { if (p.exitCode !== null || p.signalCode !== null) return r(); p.on('exit', r); p.kill('SIGKILL'); }),
    ready: async () => {
      for (let i = 0; i < 200; i++) {
        if (p.exitCode !== null) throw new Error('fake died ' + log.slice(-1500));
        try { if ((await fetch(`http://127.0.0.1:${at}/api/v1/state`)).ok) return; } catch {}
        await sleep(150);
      }
      throw new Error('fake not ready ' + log.slice(-1500));
    },
  };
}
const HEAD = 'Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,cToneFreq,DtcsCode,DtcsPolarity,RxDtcsCode,CrossMode,Mode,TStep,Skip,Power,Comment,URCALL,RPT1CALL,RPT2CALL,DVCODE';
const row = (n, name, mhz, duplex, offset, tone, hz, mode, power = '') => `${n},${name},${mhz},${duplex},${offset},${tone},${hz},88.5,023,NN,,,${mode},5.00,,${power},,,,,`;
const GOOD = [HEAD, row(1, 'Harbour Net', '146.550000', '', '0.000000', '', '88.5', 'FM'), row(2, 'Mill Creek', '442.750000', '+', '5.000000', 'Tone', '103.5', 'FM', '50W'),
  row(3, 'Morning Net', '3.920000', '', '0.000000', '', '88.5', 'LSB'), row(5, 'East Gate', '145.130000', '-', '0.600000', 'Tone', '94.8', 'FM'), row(6, 'Town Hall', '146.460000', '', '0.000000', '', '88.5', 'NFM'),
  row(7, '20m Maritime', '14.300000', '', '0.000000', '', '88.5', 'USB')].join('\n');
const BAD = [HEAD, row(1, 'Harbour Net', '146.550000', '', '0.000000', '', '88.5', 'FM'), row(2, 'Mill Creek', '442,75', '+', '5.000000', 'Tone', '103.5', 'FM').replace('442,75', 'abc'), row(3, 'East Gate', '145.130000', 'x', '0.600000', '', '94.8', 'FM')].join('\n');
const LOCAL = { 1: { freq: 7100000, mode: 'LSB', name: '40m Evening' }, 2: { freq: 'damaged' }, 3: { freq: 3920000, mode: 'LSB', name: 'Morning Net' } };
const tid = (p, id) => p.getByTestId(id);
const T = { timeout: 15000 };
const importFile = async (p, name, text, wait) => {
  await tid(p, 'mw-place-local').click(T);
  await tid(p, 'mc-import-open').click(T);
  await tid(p, 'mc-file').setInputFiles({ name, mimeType: 'text/csv', buffer: Buffer.from(text) }, T);
  await tid(p, wait).waitFor(T);
};
const browser = await X.launch();
const failures = [];
async function shoot(name, steps, extra = {}) {
  const server = serve();
  let api;
  try {
    await server.ready();
    api = await X.open(browser, server.port, { w: 1200, h: 900, theme: 'default', locale: 'ru-RU', local: LOCAL, ...extra });
    await api.mem();
    await api.page.waitForTimeout(1200);
    await steps(api.page, api);
    await api.page.mouse.move(2, 2);
    await api.page.waitForTimeout(500);
    await api.shot(name);
    L('ok', name, 'text:', (await tid(api.page, 'ui-dialog-panel').innerText(T)).replaceAll('\n', ' | '), 'commands:', await api.cmds(), 'page errors:', api.errors);
  } catch (e) {
    failures.push(name);
    L('FAILED', name, String(e).slice(0, 400));
    if (api) await api.shot('FAIL-' + name).catch(() => {});
  } finally {
    if (api) await api.ctx.close();
    await server.stop();
  }
}
try {
  await shoot('csv-1-export', async (p, api) => { await api.idle(); await tid(p, 'mc-export-open').click(T); await tid(p, 'mc-export-count').waitFor(T); }, { book: BOOK, spec: { ...S705, groups: [0, 5] } });
  await shoot('csv-2-import-preview', async (p) => { await importFile(p, 'club-list.csv', GOOD, 'mc-rows'); });
  await shoot('csv-3-import-result', async (p) => { await importFile(p, 'club-list.csv', GOOD, 'mc-rows'); await tid(p, 'mc-import-go').click(T); await tid(p, 'mc-imported').waitFor(T); });
  await shoot('csv-4-import-errors', async (p) => { await importFile(p, 'club-list.csv', BAD, 'mc-errors'); });
} finally { await browser.close(); }
L(failures.length ? 'FAILURES ' + failures.join(' ') : 'ALL OK');
process.exit(failures.length ? 1 : 0);

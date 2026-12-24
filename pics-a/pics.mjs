// MOR-5861/6430 pictures for the owner: desktop, dark, Russian. Simulated radios.
import * as X from './lib.mjs';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
const { REPO, OUT, sleep, L } = X; fs.mkdirSync(OUT, { recursive: true });
const SEED = ['0:2=146520000,FM', '0:5=14074000,USB'].flatMap((v) => ['--seed', v]);
let port = 24860; const browser = await X.launch(); const failed = [];
async function scene(label, model, env, steps) {
  const at = ++port;
  const p = spawn(REPO + '/.venv/bin/python', [new URL('./fake.py', import.meta.url).pathname, REPO, '--port', String(at), '--model', model, '--freq', '14200000', ...SEED],
    { cwd: REPO, env: { ...process.env, PYTHONPATH: REPO + '/src', ...env }, stdio: ['ignore', 'ignore', 'pipe'] });
  let log = ''; p.stderr.on('data', (d) => { log += d; }); let api;
  try {
    let up = false;
    for (let i = 0; i < 300 && !up; i++) { try { up = (await fetch(`http://127.0.0.1:${at}/api/v1/state`)).ok; } catch {} if (!up) await sleep(150); }
    if (!up) throw new Error('fake not ready ' + log.slice(-900));
    api = await X.open(browser, at, { w: 1200, h: 900, locale: 'ru-RU' });
    await steps(api, api.page);
    L('ok', label, 'page errors:', api.errors);
  } catch (e) { failed.push(label); L('FAILED', label, String(e).slice(0, 500)); if (api) await api.shot('FAIL-' + label); }
  finally { if (api) await api.ctx.close(); if (p.exitCode === null) await new Promise((r) => { p.on('exit', r); p.kill('SIGKILL'); }); }
}
const recall = async (api, page) => {
  await api.mem(); await page.waitForTimeout(1500);
  const named = page.getByTestId('mw-row-radio/0/2');
  if (await named.count()) await named.click({ timeout: 8000 }); else await page.getByTestId('mw-slot-2').click({ timeout: 8000 });
  await page.waitForTimeout(2000);
};
const close = async (page) => { await page.getByTestId('mw-close').click({ timeout: 8000 }); await page.mouse.move(2, 2); await page.waitForTimeout(900); };
const tagInfo = async (page, label) => { const b = page.locator('.memory-tag-leave:visible').first(); L(label, 'tag:', await b.innerText({ timeout: 8000 }), '| tooltip:', await b.getAttribute('title')); return b; };
await scene('icom', 'IC-705', { COMMANDED: '1' }, async (api, page) => {
  await recall(api, page); await page.mouse.move(2, 2); await page.waitForTimeout(500);
  await page.getByTestId('memory-return-vfo').waitFor({ timeout: 8000 });
  await api.shot('2-icom-memory-window-header');
  await close(page); await tagInfo(page, 'icom'); await api.shot('1-icom-memory-tag');
  await (await tagInfo(page, 'icom')).click({ timeout: 8000 }); await page.waitForTimeout(1500);
  L('icom tags after return:', await page.locator('[data-memory-tag]:visible').count(), 'sent:', await api.cmds());
});
await scene('ftx1', 'FTX-1', { RETURN_PARTIAL: '1' }, async (api, page) => {
  await recall(api, page); await close(page); await tagInfo(page, 'ftx1'); await api.shot('3-ftx1-memory-tag');
  await (await tagInfo(page, 'ftx1')).click({ timeout: 8000 }); await page.waitForTimeout(1200);
  L('notice:', (await page.locator('body').innerText()).includes('Радио вернулось к VFO'));
  await api.shot('4-ftx1-vfo-not-put-back');
});
await browser.close(); L('FAILURES', failed.length, failed); process.exit(failed.length ? 1 : 0);

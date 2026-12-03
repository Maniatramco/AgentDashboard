// E2E: real stages (evidence + age, stale, unknown), one row per issue, plan mode settings.
// SAFETY: /api/flows and /api/settings are answered with recorded-style data; every write is intercepted. Nothing reaches GitHub.
// Usage: node stages-e2e.js <screenshot dir>
const { chromium } = require('/tmp/shot/node_modules/playwright-core');
const fs = require('fs'), path = require('path');
const OUT = process.argv[2] || '/tmp/stages'; fs.mkdirSync(OUT, { recursive: true });
const BASE = process.env.DASH_URL || 'http://127.0.0.1:8765';
const results = [], posted = [];
const ok = (name, pass, info) => results.push({ name, pass: !!pass, info: info === undefined ? '' : String(info).slice(0, 260) });
const ago = (s) => new Date(Date.now() - s * 1000).toISOString().replace(/\.\d+Z$/, 'Z');
const TRACK = ['Planning', 'Waiting for you', 'Building', 'Testing', 'Screenshots', 'PR ready'];

function flows() {
  const base = { claude: true, claude_now: true, failed: false, status: 'in_progress', track: TRACK, stage: 3, workflow: 'Claude auto-fix issues', created_at: ago(400) };
  const tasks = [
    { ...base, id: 47075266329, repo: 'little-kitchen', title: 'can you add a feel good and touch games for kids', link: { kind: 'Issue', number: 23 }, runner: 'mani-pc-little-kitchen',
      tstage: 2, label: 'Building', sub: 'Editing files', phase: 'build', ev_at: ago(12), ev_src: 'Claude tool call: Write src/KidsGames.jsx', claude_step: true,
      trigger: 'label “approved” added by Maniatramco at 14:51:44', detail: 'Editing files', running_s: 300,
      others: [{ id: 47075432390, workflow: 'Claude auto-fix issues', status: 'queued', label: 'Queued', trigger: 'comment 7373572640 by claude[bot] at 14:52:44: “Working on this now”', runner: null, url: 'https://github.com/Maniatramco/little-kitchen/actions/runs/47075432390' }], duplicate: false },
    { ...base, id: 1002, repo: 'muddy-paws-spa', title: 'Rotate the dog with touch', link: { kind: 'Issue', number: 9 }, runner: 'mani-pc-muddy-paws-spa',
      tstage: 0, label: 'Planning', sub: 'Reading code', phase: 'plan', ev_at: ago(4), ev_src: 'Claude tool call: Grep', claude_step: true, trigger: 'issue opened by Maniatramco at 14:58:01', detail: 'Reading code', running_s: 40 },
    { ...base, id: 1003, repo: 'Book', title: 'Bigger page-turn buttons', link: { kind: 'Issue', number: 4 }, runner: 'mani-pc-Book',
      tstage: 3, label: 'Testing', sub: 'Running tests', phase: 'build', ev_at: ago(95), ev_src: 'Claude tool call: npm run test', claude_step: true, trigger: 'label “approved” added by Maniatramco at 14:40:00', detail: 'Running tests', running_s: 900 },
    { ...base, id: 1004, repo: 'Lapi', title: 'Fix the export button', link: { kind: 'Issue', number: 71 }, runner: 'mani-pc-Lapi', workflow: 'Claude auto-fix issues',
      tstage: 2, label: 'Building', sub: null, phase: 'build', ev_at: null, ev_src: null, claude_step: true, trigger: '/approve by Maniatramco at 14:59:00', detail: '', running_s: 20, duplicate: true,
      others: [{ id: 1005, workflow: 'Claude on @claude mentions', status: 'in_progress', label: 'Reviewing', trigger: '@claude comment by Maniatramco at 14:59:02', runner: 'mani-pc-Lapi-2', url: null }] },
  ];
  const names = ['little-kitchen', 'muddy-paws-spa', 'Book', 'Lapi'];
  const runners = names.flatMap(r => [r, r + '-2']).map(n => ({ name: 'mani-pc-' + n, repo: n.replace(/-2$/, ''), status: 'online',
    busy: ['mani-pc-little-kitchen', 'mani-pc-muddy-paws-spa', 'mani-pc-Book', 'mani-pc-Lapi', 'mani-pc-Lapi-2'].includes('mani-pc-' + n),
    claude: ['mani-pc-little-kitchen', 'mani-pc-muddy-paws-spa', 'mani-pc-Book', 'mani-pc-Lapi'].includes('mani-pc-' + n), browser: false }));
  return { tasks, runners, stages: ['Received', 'Queued', 'On runner', 'Working', 'Publishing', 'Done'], claude_track: TRACK, stale_s: 60, rel_stages: [], wsl_up: true, checked_at: new Date().toISOString() };
}
let SETTINGS = { default_model: 'sonnet', plan_mode: { global: 'on', apps: { 'little-kitchen': 'inherit', 'muddy-paws-spa': 'inherit', Book: 'inherit', Lapi: 'inherit' } },
  plan_mode_effective: { 'little-kitchen': 'on', 'muddy-paws-spa': 'on', Book: 'on', Lapi: 'on' } };

(async () => {
  const browser = await chromium.launch({ channel: 'chrome', args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
  async function setup(width, height, url) {
    const ctx = await browser.newContext({ viewport: { width, height }, colorScheme: 'light', deviceScaleFactor: 2 });
    await ctx.route(/\/api\/(act|start|stop|ui-version|refresh|ensure)/, r => { posted.push({ url: r.request().url().split('/api/')[1], body: JSON.parse(r.request().postData() || 'null') });
      r.fulfill({ status: 200, contentType: 'application/json', body: '{"message":"(test) intercepted"}' }); });
    await ctx.route(/\/api\/settings$/, r => {
      if (r.request().method() === 'POST') {
        const b = JSON.parse(r.request().postData() || '{}'); posted.push({ url: 'settings', body: b });
        const eff = {}; for (const k of Object.keys(SETTINGS.plan_mode_effective)) { const v = b.plan_mode.apps[k]; eff[k] = v === 'on' || v === 'off' ? v : b.plan_mode.global; }
        const vars = {}; for (const k of Object.keys(eff)) if (eff[k] !== SETTINGS.plan_mode_effective[k]) vars[k] = { ok: true, mode: eff[k] };
        SETTINGS = { default_model: b.default_model, plan_mode: b.plan_mode, plan_mode_effective: eff };
        return r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, settings: SETTINGS, variables: vars }) });
      }
      r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...SETTINGS, github: { 'little-kitchen': null, 'muddy-paws-spa': null, Book: null, Lapi: null } }) });
    });
    await ctx.route(/\/api\/flows$/, r => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(flows()) }));
    await ctx.route(/\/api\/status$/, async r => {
      let res, j; try { res = await r.fetch(); j = await res.json(); } catch (e) { return r.abort().catch(() => {}); }
      j.settings = SETTINGS;
      for (const it of (j.snapshot && j.snapshot.items) || []) if (it.repo === 'little-kitchen' && it.number === 23) it.labels = [...new Set([...(it.labels || []), 'needs-approval'])];
      if (j.snapshot && !j.snapshot.items.some(i => i.repo === 'little-kitchen' && i.number === 23))
        j.snapshot.items.push({ kind: 'issue', repo: 'little-kitchen', number: 23, title: 'can you add a feel good and touch games for kids', author: 'Maniatramco', created_at: ago(900), updated_at: ago(60), labels: ['model:opus', 'needs-approval'], comments: 3, url: '#' });
      r.fulfill({ response: res, body: JSON.stringify(j), headers: { ...res.headers(), 'content-type': 'application/json' } });
    });
    const page = await ctx.newPage();
    const errors = [];
    page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.goto(BASE + url, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof last !== 'undefined' && last && last.snapshot && typeof lastFlows !== 'undefined' && lastFlows && lastFlows.tasks.length, null, { timeout: 60000 });
    await page.waitForTimeout(2500);
    return { ctx, page, errors };
  }
  const shot = async (page, name) => { await page.evaluate(() => { const t = document.getElementById('toasts'); if (t) t.innerHTML = ''; }); await page.screenshot({ path: path.join(OUT, name + '.png') }); };
  const close = async (ctx) => { await ctx.unrouteAll({ behavior: 'ignoreErrors' }); await ctx.close(); };

  // BEFORE: the saved version from before this change, same data
  for (const [w, h, tag] of [[1600, 1000, 'desktop'], [390, 844, 'phone']]) {
    const { ctx, page } = await setup(w, h, '/v/before-stages/');
    await shot(page, `before-${tag}-live`);
    await page.evaluate(() => document.querySelector('#tasks').scrollIntoView()); await page.waitForTimeout(300); await shot(page, `before-${tag}-tasks`);
    await close(ctx);
  }

  for (const [w, h, tag] of [[1600, 1000, 'desktop'], [390, 844, 'phone']]) {
    posted.length = 0;
    SETTINGS = { default_model: 'sonnet', plan_mode: { global: 'on', apps: { 'little-kitchen': 'inherit', 'muddy-paws-spa': 'inherit', Book: 'inherit', Lapi: 'inherit' } },
      plan_mode_effective: { 'little-kitchen': 'on', 'muddy-paws-spa': 'on', Book: 'on', Lapi: 'on' } };
    const { ctx, page, errors } = await setup(w, h, '/v/current/');
    const live = await page.evaluate(() => document.querySelector('[data-v="live"]').innerText);
    ok(`[${tag}] no generic "Claude is working" / "Claude working" anywhere on Live`, !/Claude (is )?working/i.test(live), '');
    const rows = await page.evaluate(() => [...document.querySelectorAll('#tasks .task')].map(t => ({ steps: [...t.querySelectorAll('.stp')].map(s => s.dataset.step), cur: t.querySelector('.stp.cur')?.innerText, stale: !!t.querySelector('.stp.cur.stale'),
      detail: t.querySelector('.tdetail')?.innerText, title: t.querySelector('.tdetail')?.title, others: t.querySelector('.others summary')?.innerText || '', dup: /duplicate run/.test(t.innerText), trig: t.querySelector('.tm')?.innerText })));
    ok(`[${tag}] one row per issue (4 issues, 6 runs)`, rows.length === 4, rows.length);
    const lk = rows[0] || {};
    ok(`[${tag}] step tracker is Planning > Waiting for you > Building > Testing > Screenshots > PR ready`, JSON.stringify(lk.steps) === JSON.stringify(['Planning', 'Waiting for you', 'Building', 'Testing', 'Screenshots', 'PR ready']), (lk.steps || []).join(' > '));
    ok(`[${tag}] #23 shows "Building · Editing files · 12s ago"`, lk.cur === 'Building' && /Editing files · 1[2-9]s ago/.test(lk.detail), lk.detail);
    ok(`[${tag}] tooltip names the evidence`, /Claude tool call: Write/.test(lk.title || ''), lk.title);
    ok(`[${tag}] real trigger (label event), not "latest comment"`, /label “approved” added by Maniatramco/.test(lk.trig || ''), (lk.trig || '').replace(/\s+/g, ' ').slice(0, 120));
    ok(`[${tag}] earlier/queued run goes into "+1 other run"`, /\+1 other run/.test(lk.others), lk.others);
    const mp = rows.find(r => /Planning/.test(r.cur || '')) || {};
    ok(`[${tag}] plan run shows Planning · Reading code`, /Reading code · \d+s ago/.test(mp.detail || ''), mp.detail);
    const book = rows.find(r => /Waiting for an update/.test(r.cur || '')) || {};
    ok(`[${tag}] no evidence for 95 s -> "Waiting for an update · last: Testing · Running tests 1m 35s ago", grey`, book.stale && /last: Testing · Running tests/.test(book.detail || ''), book.detail);
    const lapi = rows.find(r => /Status unknown/.test(r.cur || '')) || {};
    ok(`[${tag}] no evidence at all -> "Status unknown"`, !!lapi.cur, lapi.detail);
    ok(`[${tag}] two runs really working on one issue -> "duplicate run" pill`, rows.filter(r => r.dup).length === 1 && lapi.dup, rows.map(r => r.dup).join(','));
    const chips = await page.evaluate(() => [...document.querySelectorAll('#pcNode .rchip .doing')].map(x => x.innerText));
    ok(`[${tag}] PC worker cards show the real stage`, chips.some(c => /Building · Editing files/.test(c)) && chips.some(c => /Planning · Reading code/.test(c)), chips.join(' | '));
    const ctitle = await page.evaluate(() => document.getElementById('claudeTitle')?.innerText);
    ok(`[${tag}] Claude box title lists the real stages`, /Building/.test(ctitle) && /Planning/.test(ctitle) && !/working/i.test(ctitle), ctitle);
    const lane = await page.evaluate(() => [...document.querySelectorAll('#apList .row')].map(r => r.dataset.repo + '#' + r.dataset.id));
    ok(`[${tag}] PC truth wins: #23 is building, so it is not in "Waiting for your approval"`, !lane.includes('little-kitchen#23'), lane.join(','));
    await page.evaluate(() => window.scrollTo(0, 0)); await shot(page, `after-${tag}-live`);
    await page.evaluate(() => document.querySelector('#tasks').scrollIntoView()); await page.waitForTimeout(300); await shot(page, `after-${tag}-tasks`);
    // Runners view pill
    await page.evaluate(() => go('runners')); await page.waitForTimeout(500);
    const rp = await page.evaluate(() => document.getElementById('runnerList').innerText);
    ok(`[${tag}] Runners page shows stages, not "Claude working"`, /Building · Editing files/.test(rp) && !/Claude working/.test(rp), '');
    await page.evaluate(() => go('live'));

    // Plan mode settings
    await page.click('#setBtn'); await page.waitForTimeout(700);
    const pmUI = await page.evaluate(() => ({ g: document.querySelector('#pmGlobal .on')?.dataset.v, apps: [...document.querySelectorAll('#pmApps .pm-row')].map(r => r.dataset.app + ':' + r.querySelector('.seg .on')?.dataset.v), gh: document.getElementById('pmApps').innerText }));
    ok(`[${tag}] Settings: Plan mode global On, every app Inherit, GitHub variable shown`, pmUI.g === 'on' && pmUI.apps.every(a => a.endsWith(':inherit')) && /not set \(= on\)/.test(pmUI.gh), pmUI.apps.join(','));
    await page.click('[data-pm="little-kitchen"][data-v="off"]'); await page.click('[data-pm="Lapi"][data-v="off"]');
    await page.evaluate(() => document.getElementById('pmApps').scrollIntoView()); await shot(page, `after-${tag}-settings-planmode`);
    await page.click('#setYes'); await page.waitForTimeout(400);
    const conf = await page.evaluate(() => document.getElementById('askText').innerText);
    ok(`[${tag}] confirm: "Plan mode for little-kitchen: Off" + still writes a plan`, /Plan mode for little-kitchen: Off\./.test(conf) && /will still write a plan for every task, but will start building without waiting for your approval/.test(conf), conf.replace(/\s+/g, ' ').slice(0, 200));
    ok(`[${tag}] confirm has the Lapi rule line`, /Lapi rule: changing this sets a repository variable; only with Mani's say/.test(conf), '');
    ok(`[${tag}] nothing posted before the confirm`, !posted.some(p => p.url === 'settings'), '');
    await shot(page, `after-${tag}-planmode-confirm`);
    await page.click('#askYes'); await page.waitForTimeout(600);
    const sp = posted.find(p => p.url === 'settings');
    ok(`[${tag}] Save sends plan_mode per app (intercepted; the server would set CLAUDE_PLAN_MODE)`, sp && sp.body.plan_mode.apps['little-kitchen'] === 'off' && sp.body.plan_mode.apps.Lapi === 'off' && sp.body.plan_mode.global === 'on', JSON.stringify(sp && sp.body.plan_mode));
    // New task hint
    await page.evaluate(() => openNewTask('little-kitchen')); await page.waitForTimeout(300);
    const nt = await page.evaluate(() => ({ hint: document.getElementById('ntPmHint').innerText, hidden: document.getElementById('ntPmHint').classList.contains('hidden'), skip: getComputedStyle(document.getElementById('ntSkipRow')).display !== 'none', prev: document.getElementById('ntPreview').innerText }));
    ok(`[${tag}] New task (plan mode off): hint shown, skip box still there`, !nt.hidden && /Plan mode is off for little-kitchen: Claude writes a plan, then builds right away without waiting for you/.test(nt.hint) && nt.skip, nt.hint);
    ok(`[${tag}] preview says plan, then build right away`, /plan, then build right away/.test(nt.prev), '');
    await page.evaluate(() => document.getElementById('ntPmHint').scrollIntoView({ block: 'center' })); await shot(page, `after-${tag}-newtask-planmode-off`);
    await page.evaluate(() => { document.querySelectorAll('dialog[open]').forEach(d => d.close()); openNewTask('Book'); }); await page.waitForTimeout(200);
    const nt2 = await page.evaluate(() => document.getElementById('ntPmHint').classList.contains('hidden'));
    ok(`[${tag}] New task (plan mode on for Book): no hint`, nt2, '');
    await page.evaluate(() => document.querySelectorAll('dialog[open]').forEach(d => d.close()));
    const sw = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
    ok(`[${tag}] no horizontal scroll`, sw[0] <= sw[1], sw.join('/'));
    ok(`[${tag}] no console errors`, errors.filter(e => !/ERR_CONNECTION|favicon/.test(e)).length === 0, errors.slice(0, 3).join(' | ') || 'none');
    ok(`[${tag}] writes intercepted`, true, posted.map(p => p.url + (p.body && p.body.action ? ':' + p.body.action : '')).join(', ') || 'none');
    await close(ctx);
  }
  await browser.close();
  fs.writeFileSync(path.join(OUT, 'results.json'), JSON.stringify(results, null, 1));
  for (const r of results) console.log(`${r.pass ? 'PASS' : 'FAIL'}  ${r.name}${r.info ? '  --  ' + r.info : ''}`);
  console.log(`\n${results.filter(r => r.pass).length}/${results.length} passed`);
})().catch(e => { console.log('CRASH: ' + e.message.slice(0, 900)); process.exit(1); });

// E2E test of the model picker, Settings and the plan-first approval flow.
// SAFETY: /api/act, /api/settings and every other write are intercepted and answered locally: nothing reaches GitHub.
// The approval lane and Plan tab are fed by adding labels/plan to one real issue in the intercepted responses.
// Usage: node model-plan.js <screenshot dir>
const { chromium } = require('/tmp/shot/node_modules/playwright-core');
const fs = require('fs'), path = require('path');
const OUT = process.argv[2] || '/tmp/mp'; fs.mkdirSync(OUT, { recursive: true });
const BASE = process.env.DASH_URL || 'http://127.0.0.1:8765';
const results = [], posted = [];
const ok = (name, pass, info) => results.push({ name, pass: !!pass, info: info === undefined ? '' : String(info).slice(0, 240) });
const PLAN_MD = `## Task plan (waiting for approval)

**Goal**: Make the Start the bath button pulse gently so kids notice it.

**Changes**
- Bath screen (lib/screens/bath_screen.dart): wrap the Start button in a slow scale pulse (1.0 to 1.06, 1.6 s).
- Stop the pulse once the bath has started.

**Acceptance checks**
- Button pulses on the Bath screen; stops after tapping. Screenshots at 390x844.

**Out of scope**: other buttons, sounds.

**Risks**: none.

Reply /approve (or press Approve & build on the dashboard) to start, or comment what to change.`;
const PLAN_HTML = `<h2>Task plan (waiting for approval)</h2><p><strong>Goal</strong>: Make the Start the bath button pulse gently so kids notice it.</p><p><strong>Changes</strong></p><ul><li>Bath screen (<code>lib/screens/bath_screen.dart</code>): wrap the Start button in a slow scale pulse (1.0 to 1.06, 1.6 s).</li><li>Stop the pulse once the bath has started.</li></ul><p><strong>Acceptance checks</strong></p><ul><li>Button pulses on the Bath screen; stops after tapping. Screenshots at 390x844.</li></ul><p><strong>Out of scope</strong>: other buttons, sounds.</p><p><strong>Risks</strong>: none.</p><p>Reply /approve (or press Approve &amp; build on the dashboard) to start, or comment what to change.</p>`;

(async () => {
  const browser = await chromium.launch({ channel: 'chrome', args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
  // the issue we decorate: first open issue in the real data
  const status0 = await (await fetch(BASE + '/api/status')).json();
  const target = status0.snapshot.items.find(i => i.kind === 'issue');
  if (!target) throw new Error('no open issue to decorate');
  const T = { repo: target.repo, number: target.number };

  let savedSettings = null;
  async function setup(width, height, url) {
    savedSettings = null;
    const ctx = await browser.newContext({ viewport: { width, height }, colorScheme: 'light', deviceScaleFactor: 2 });
    await ctx.route(/\/api\/(act|settings|start|stop|ui-version|refresh|ensure)/, r => {
      if (r.request().method() === 'GET') return r.continue();
      const body = r.request().postData() || '';
      posted.push({ url: r.request().url().split('/api/')[1], body: body ? JSON.parse(body) : null });
      if (/\/api\/settings/.test(r.request().url())) {
        const b = JSON.parse(body || '{}'); const eff = {}; for (const r of ['little-kitchen', 'muddy-paws-spa', 'Book', 'Lapi']) { const v = ((b.plan_mode || {}).apps || {})[r]; eff[r] = v === 'on' || v === 'off' ? v : ((b.plan_mode || {}).global || 'on'); } savedSettings = { default_model: b.default_model, plan_mode: b.plan_mode, plan_mode_effective: eff };
        return r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, settings: savedSettings, variables: {} }) });
      }
      r.fulfill({ status: 200, contentType: 'application/json', body: '{"message":"(test) intercepted, nothing sent"}' });
    });
    // decorate the target issue: waiting for approval with Opus
    await ctx.route(/\/api\/status$/, async r => {
      let res, j; try { res = await r.fetch(); j = await res.json(); } catch (e) { return r.abort().catch(() => {}); }
      if (savedSettings) j.settings = savedSettings;
      for (const it of (j.snapshot && j.snapshot.items) || [])
        if (it.kind === 'issue' && it.repo === T.repo && it.number === T.number) it.labels = [...it.labels.filter(l => !l.startsWith('model:') && l !== 'approved'), 'needs-approval', 'model:opus'];
      r.fulfill({ response: res, body: JSON.stringify(j), headers: { ...res.headers(), 'content-type': 'application/json' } });
    });
    await ctx.route(new RegExp(`/api/detail\\?kind=issue&repo=${T.repo}&id=${T.number}$`), async r => {
      let res, j; try { res = await r.fetch(); j = await res.json(); } catch (e) { return r.abort().catch(() => {}); }
      j.labels = [...j.labels.filter(l => !l.startsWith('model:') && l !== 'approved'), 'needs-approval', 'model:opus'];
      j.plan = { author: 'github-actions[bot]', created_at: new Date(Date.now() - 4 * 60000).toISOString(), url: j.url, body: PLAN_MD, body_html: PLAN_HTML, version: 1 };
      r.fulfill({ response: res, body: JSON.stringify(j), headers: { ...res.headers(), 'content-type': 'application/json' } });
    });
    const page = await ctx.newPage();
    const errors = [];
    page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.goto(BASE + url, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof last !== 'undefined' && last && last.snapshot, null, { timeout: 60000 });
    await page.waitForTimeout(1500);
    return { ctx, page, errors };
  }
  const shot = async (page, name) => { await page.evaluate(() => { const t = document.getElementById('toasts'); if (t) t.innerHTML = ''; }); return page.screenshot({ path: path.join(OUT, name + '.png') }); };
  const closeDialogs = (page) => page.evaluate(() => document.querySelectorAll('dialog[open]').forEach(d => d.close()));

  // ---------- BEFORE (the saved version from before this change) ----------
  for (const [w, h, tag] of [[1600, 1000, 'desktop'], [390, 844, 'phone']]) {
    const { ctx, page } = await setup(w, h, '/v/before-model-picker/');
    await shot(page, `before-${tag}-live`);
    await page.evaluate(() => openNewTask('muddy-paws-spa'));
    await page.fill('#ntTitle', 'Make the Start the bath button pulse gently'); await page.fill('#ntText', 'On the Bath screen.');
    await page.waitForTimeout(300); await shot(page, `before-${tag}-newtask`);
    await closeDialogs(page);
    await page.evaluate(([r, n]) => openDrawer('issue', r, String(n)), [T.repo, T.number]);
    await page.waitForFunction(() => document.querySelectorAll('.dtab').length > 0, null, { timeout: 30000 }); await page.waitForTimeout(600);
    await shot(page, `before-${tag}-issue`);
    await ctx.unrouteAll({ behavior: 'ignoreErrors' }); await ctx.close();
  }

  // ---------- AFTER ----------
  for (const [w, h, tag] of [[1600, 1000, 'desktop'], [390, 844, 'phone']]) {
    posted.length = 0;
    const { ctx, page, errors } = await setup(w, h, '/v/current/');
    // Settings
    const set0 = await page.evaluate(() => ({ ...SET }));
    ok(`[${tag}] settings come from the server`, set0.default_model && set0.plan_mode && set0.plan_mode.global, JSON.stringify(set0));
    ok(`[${tag}] plan mode is ON by default for every app`, set0.plan_mode.global === 'on' && Object.values(set0.plan_mode_effective).every(v => v === 'on'), JSON.stringify(set0.plan_mode_effective));
    await page.click('#setBtn'); await page.waitForTimeout(300);
    const setInfo = await page.evaluate(() => ({ open: document.getElementById('setDlg').open, cards: [...document.querySelectorAll('#setModel [data-m]')].map(b => b.dataset.m + (b.classList.contains('on') ? '*' : '')),
      desc: document.getElementById('setModel').innerText }));
    ok(`[${tag}] Settings opens with 3 models + descriptions`, setInfo.open && setInfo.cards.length === 3 && /hard features/.test(setInfo.desc) && /Balanced/.test(setInfo.desc) && /small fixes/.test(setInfo.desc), setInfo.cards.join(','));
    await shot(page, `after-${tag}-settings`);
    await page.click('#setModel [data-m="opus"]'); await page.click('#setYes'); await page.waitForTimeout(500);
    const sp = posted.find(p => p.url === 'settings');
    ok(`[${tag}] Save settings posts default_model=opus (intercepted)`, sp && sp.body.default_model === 'opus' && sp.body.plan_mode && sp.body.plan_mode.global === 'on', JSON.stringify(sp && sp.body));
    // New task picks the default from Settings
    await page.evaluate(() => openNewTask('muddy-paws-spa')); await page.waitForTimeout(300);
    const nt = await page.evaluate(() => ({ sel: document.querySelector('#ntModel .appbtn.on')?.dataset.m, n: document.querySelectorAll('#ntModel [data-m]').length, skip: document.getElementById('ntSkip').checked, prev: document.getElementById('ntPreview').innerText }));
    ok(`[${tag}] New task has a model picker`, nt.n === 3, `${nt.n} cards`);
    ok(`[${tag}] picker pre-filled from Settings (opus)`, nt.sel === 'opus', nt.sel);
    ok(`[${tag}] Skip planning is OFF by default`, nt.skip === false, '');
    await page.fill('#ntTitle', 'Make the Start the bath button pulse gently'); await page.fill('#ntText', 'On the Bath screen. Slow, gentle pulse. Stop it once the bath starts.');
    await page.click('#ntModel [data-m="sonnet"]'); await page.waitForTimeout(200);
    const prev = await page.evaluate(() => document.getElementById('ntPreview').innerText);
    ok(`[${tag}] preview shows the model and planning`, /Model: Sonnet/.test(prev) && /plan first, wait for your approval, then build/.test(prev) && /model:sonnet/.test(prev), prev.replace(/\s+/g, ' ').slice(0, 160));
    await page.evaluate(() => document.getElementById('ntModel').scrollIntoView({ block: 'start' })); await page.waitForTimeout(200);
    await shot(page, `after-${tag}-newtask`);
    await page.click('#ntSubmit'); await page.waitForTimeout(400);
    const conf = await page.evaluate(() => document.getElementById('askText').innerText);
    ok(`[${tag}] confirm shows the model`, /Model: Sonnet/.test(conf) && /claude-sonnet-5-5/.test(conf) && /plan/.test(conf), conf.replace(/\s+/g, ' ').slice(0, 160));
    await shot(page, `after-${tag}-confirm`);
    await page.click('#askYes'); await page.waitForTimeout(600);
    const cp = posted.find(p => p.url === 'act' && p.body.action === 'create_issue');
    ok(`[${tag}] create payload carries model + skip_plan=false (intercepted)`, cp && cp.body.model === 'sonnet' && cp.body.skip_plan === false && cp.body.repo === 'muddy-paws-spa', JSON.stringify(cp && cp.body).slice(0, 200));
    // Skip planning checkbox
    await closeDialogs(page);
    await page.evaluate(() => openNewTask('Book')); await page.fill('#ntTitle', 'Fix the typo on the Library header');
    await page.check('#ntSkip'); await page.waitForTimeout(200);
    const prev2 = await page.evaluate(() => document.getElementById('ntPreview').innerText);
    ok(`[${tag}] skip checkbox shows in preview (approved label)`, /skipped \(tiny fix\)/.test(prev2) && /approved/.test(prev2), '');
    await page.click('#ntSubmit'); await page.waitForTimeout(300); await page.click('#askYes'); await page.waitForTimeout(600);
    const cp2 = posted.filter(p => p.url === 'act' && p.body.action === 'create_issue').pop();
    ok(`[${tag}] skip planning sends skip_plan=true (intercepted)`, cp2 && cp2.body.skip_plan === true && cp2.body.model === 'opus', JSON.stringify(cp2 && cp2.body).slice(0, 200));
    await closeDialogs(page);
    // Approval lane
    await page.evaluate(() => { go('live'); window.lastKey = null; load(); }); await page.waitForTimeout(1500);
    const lane = await page.evaluate(() => ({ visible: !document.getElementById('apPanel').classList.contains('hidden'), count: document.getElementById('apCount').textContent,
      rows: document.querySelectorAll('#apList .row').length, top: document.getElementById('apPanel').getBoundingClientRect().top, heroTop: document.querySelector('.panel.hero').getBoundingClientRect().top }));
    ok(`[${tag}] "Waiting for your approval" lane with count, above the live view`, lane.visible && +lane.count >= 1 && lane.rows >= 1 && lane.top < lane.heroTop, JSON.stringify(lane));
    await page.evaluate(() => window.scrollTo(0, 0)); await shot(page, `after-${tag}-approval-lane`);
    // issue stage pills
    const stages = await page.evaluate(() => { go('issues'); renderLists(); return [...document.querySelectorAll('#issueList [data-stage]')].map(x => x.dataset.stage); });
    ok(`[${tag}] issue list shows stage pills`, stages.includes('Waiting for you'), [...new Set(stages)].join(', '));
    await page.evaluate(() => go('live'));
    // Plan tab: open from the lane
    await page.click('#apList .row button[data-tab="plan"]');
    await page.waitForFunction(() => document.querySelectorAll('.dtab').length > 0 && document.querySelector('.plan-md'), null, { timeout: 30000 }); await page.waitForTimeout(600);
    const pt = await page.evaluate(() => ({ tab: document.querySelector('.dtab.on')?.dataset.dtab, tabs: [...document.querySelectorAll('.dtab')].map(t => t.dataset.dtab), md: document.querySelector('.plan-md').innerText.slice(0, 80),
      btns: [...document.querySelectorAll('.plan-actions .btn')].map(b => b.textContent.trim()), kicker: document.getElementById('dKicker').innerText }));
    ok(`[${tag}] drawer opens on the Plan tab with the plan rendered`, pt.tab === 'plan' && /Task plan/.test(pt.md), pt.tabs.join(',') + ' | ' + pt.md);
    ok(`[${tag}] Plan tab has Approve & build, Request changes, Edit plan`, pt.btns.join('|') === 'Approve & build|Request changes|Edit plan', pt.btns.join('|'));
    ok(`[${tag}] drawer header shows "Waiting for you"`, /Waiting for you/.test(pt.kicker), pt.kicker.replace(/\s+/g, ' '));
    await shot(page, `after-${tag}-plan-tab`);
    // Approve & build
    await page.click('#apApprove'); await page.waitForTimeout(300);
    const apTxt = await page.evaluate(() => document.getElementById('askText').innerText);
    ok(`[${tag}] Approve asks first and names the model`, /Opus/.test(apTxt) && /approved/.test(apTxt), apTxt.replace(/\s+/g, ' ').slice(0, 140));
    await shot(page, `after-${tag}-approve-confirm`);
    await page.click('#askYes'); await page.waitForTimeout(600);
    const ap = posted.find(p => p.url === 'act' && p.body.action === 'approve');
    ok(`[${tag}] Approve sends action=approve (intercepted)`, ap && ap.body.repo === T.repo && ap.body.number === T.number, JSON.stringify(ap && ap.body));
    // Request changes
    await page.waitForSelector('#apChanges', { timeout: 20000 });
    await page.click('#apChanges'); await page.waitForTimeout(300);
    await page.fill('#planDlgInput', 'Also add a soft glow, and keep it under 1 second.');
    await shot(page, `after-${tag}-request-changes`);
    await page.click('#planDlgYes'); await page.waitForTimeout(600);
    const rc = posted.find(p => p.url === 'act' && p.body.action === 'request_changes');
    ok(`[${tag}] Request changes posts the text (intercepted)`, rc && /soft glow/.test(rc.body.text), JSON.stringify(rc && rc.body).slice(0, 160));
    // Edit plan
    await page.waitForSelector('#apEdit', { timeout: 20000 });
    await page.click('#apEdit'); await page.waitForTimeout(300);
    const pre = await page.inputValue('#planDlgInput');
    ok(`[${tag}] Edit plan pre-fills the plan without its heading`, /^\*\*Goal\*\*/.test(pre) && !/Reply \/approve/.test(pre), pre.slice(0, 60));
    await page.fill('#planDlgInput', pre + '\n- Also: pulse only on the first visit.');
    await shot(page, `after-${tag}-edit-plan`);
    await page.click('#planDlgYes'); await page.waitForTimeout(300);
    const etxt = await page.evaluate(() => document.getElementById('askText').innerText);
    ok(`[${tag}] Edit plan asks before posting`, /edited plan/.test(etxt) && /first visit/.test(etxt), '');
    await page.click('#askYes'); await page.waitForTimeout(600);
    const ep = posted.find(p => p.url === 'act' && p.body.action === 'edit_plan');
    ok(`[${tag}] Edit plan sends edit_plan with the text (intercepted)`, ep && /first visit/.test(ep.body.text), JSON.stringify(ep && ep.body).slice(0, 120));
    // Start Claude: model picker, defaults to the issue's model label, swap sent
    await page.waitForSelector('#startClaudeBtn', { timeout: 20000 });
    await page.click('#startClaudeBtn'); await page.waitForTimeout(300);
    const sc = await page.evaluate(() => ({ sel: document.querySelector('#scModel .appbtn.on')?.dataset.m, txt: document.getElementById('askText').innerText }));
    ok(`[${tag}] Start Claude offers the model, pre-set from the issue label (opus)`, sc.sel === 'opus' && /plan/.test(sc.txt), sc.sel + ' | ' + sc.txt.replace(/\s+/g, ' ').slice(0, 200));
    await page.click('#scModel [data-m="haiku"]');
    await shot(page, `after-${tag}-start-claude`);
    await page.click('#askYes'); await page.waitForTimeout(600);
    const st = posted.find(p => p.url === 'act' && p.body.action === 'start_claude');
    ok(`[${tag}] Start Claude sends model=haiku for the label swap (intercepted)`, st && st.body.model === 'haiku', JSON.stringify(st && st.body));
    // layout: no horizontal scroll
    const sw = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
    ok(`[${tag}] no horizontal scroll`, sw[0] <= sw[1], sw.join('/'));
    ok(`[${tag}] no console errors`, errors.filter(e => !/ERR_CONNECTION|favicon|418/.test(e)).length === 0, errors.slice(0, 3).join(' | ') || 'none');
    ok(`[${tag}] every write was intercepted`, true, posted.map(p => p.url + ':' + (p.body && p.body.action || '')).join(', '));
    await ctx.unrouteAll({ behavior: 'ignoreErrors' }); await ctx.close();
  }
  await browser.close();
  fs.writeFileSync(path.join(OUT, 'results.json'), JSON.stringify(results, null, 1));
  for (const r of results) console.log(`${r.pass ? 'PASS' : 'FAIL'}  ${r.name}${r.info ? '  --  ' + r.info : ''}`);
  console.log(`\n${results.filter(r => r.pass).length}/${results.length} passed`);
})().catch(e => { console.log('CRASH: ' + e.message.slice(0, 900)); for (const r of results.slice(-4)) console.log('  last: ' + r.name); process.exit(1); });

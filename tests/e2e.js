// End-to-end test of the dashboard. Runs in WSL headless Chrome against http://127.0.0.1:8765.
// SAFETY: every write endpoint is intercepted and answered locally, so nothing reaches GitHub or the PC.
// Usage: node e2e.js <screenshot dir> <tag>
const { chromium } = require('/tmp/shot/node_modules/playwright-core');
const fs = require('fs'), path = require('path');
const OUT = process.argv[2] || '/tmp/e2e', TAG = process.argv[3] || 'run';
fs.mkdirSync(OUT, { recursive: true });
const URL = (process.env.DASH_URL || 'http://127.0.0.1:8765') + '/v/current/';
const results = []; const blocked = [];
const ok = (j, name, pass, info) => results.push({ j, name, pass: !!pass, info: info === undefined ? '' : String(info).slice(0, 220) });

(async () => {
  const browser = await chromium.launch({ channel: 'chrome', args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
  const ctx = await browser.newContext({ viewport: { width: 1600, height: 1000 }, colorScheme: 'light' });
  await ctx.route(/\/api\/(act|settings|start|stop|ui-version|refresh|ensure)/, r => { blocked.push(r.request().url().split('/api/')[1] + ' ' + (r.request().postData() || '').slice(0, 80)); r.fulfill({ status: 418, contentType: 'application/json', body: '{"message":"blocked by e2e test"}' }); });
  const page = await ctx.newPage();
  const errors = [];
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  const shot = async (name) => page.screenshot({ path: path.join(OUT, `${TAG}-${name}.png`) });
  const sleep = ms => page.waitForTimeout(ms);
  await page.goto(URL, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => typeof last !== 'undefined' && last && last.snapshot && typeof lastFlows !== 'undefined' && lastFlows, null, { timeout: 60000 });
  await sleep(1500);
  const snap = await page.evaluate(() => last.snapshot);

  // ---------- Journey 1: manage apps ----------
  await shot('j1-live');
  const views = ['live', 'prs', 'issues', 'runs', 'runners', 'pc'];
  for (const v of views) {
    await page.click(`.navbtn[data-view="${v}"]`); await sleep(500);
    const info = await page.evaluate((v) => ({ visible: !!document.querySelector(`.view[data-v="${v}"].on`), rows: document.querySelectorAll(`.view[data-v="${v}"] .row`).length, title: document.getElementById('viewTitle').textContent }), v);
    ok(1, `view ${v} opens`, info.visible, `${info.title}, ${info.rows} rows`);
    await shot(`j1-view-${v}`);
  }
  const counts = await page.evaluate(() => ({ nPr: document.getElementById('nPr').textContent, nIssue: document.getElementById('nIssue').textContent,
    prRows: (() => { go('prs'); statusFilter.prs = 'all'; repoFilter = null; renderLists(); return document.querySelectorAll('#prList .row').length; })(),
    issueRows: document.querySelectorAll('#issueList .row').length }));
  const snapPr = snap.items.filter(i => i.kind === 'pr').length, snapIssue = snap.items.filter(i => i.kind === 'issue').length;
  ok(1, 'nav counts match data', +counts.nPr === snapPr && +counts.nIssue === snapIssue, `PRs ${counts.nPr}/${snapPr}, issues ${counts.nIssue}/${snapIssue}, rows ${counts.prRows}/${counts.issueRows}`);
  fs.writeFileSync(path.join(OUT, `${TAG}-counts.json`), JSON.stringify({ prs: snap.items.filter(i => i.kind === 'pr').map(i => i.repo + '#' + i.number), issues: snap.items.filter(i => i.kind === 'issue').map(i => i.repo + '#' + i.number) }));
  // PR drawer with screenshots
  const pr = snap.items.find(i => i.kind === 'pr' && i.screenshots) || snap.items.find(i => i.kind === 'pr');
  await page.evaluate(([r, n]) => openDrawer('pr', r, String(n)), [pr.repo, pr.number]);
  await page.waitForFunction(() => document.querySelectorAll('.dtab').length > 0, null, { timeout: 30000 });
  await sleep(800);
  const tabs = await page.$$eval('.dtab', ts => ts.map(t => t.dataset.dtab));
  ok(1, `PR drawer tabs (${pr.repo} #${pr.number})`, tabs.length >= 4, tabs.join(', '));
  for (const t of tabs) {
    await page.click(`.dtab[data-dtab="${t}"]`); await sleep(500);
    const info = await page.evaluate(() => ({ len: document.getElementById('dBody').innerText.trim().length, imgs: [...document.querySelectorAll('#dBody img')].filter(i => i.complete && i.naturalWidth > 0).length, broken: [...document.querySelectorAll('#dBody img')].filter(i => i.complete && i.naturalWidth === 0).length }));
    ok(1, `PR tab "${t}" has content`, info.len > 10, `${info.len} chars, ${info.imgs} images loaded, ${info.broken} broken`);
    await shot(`j1-pr-${t}`);
  }
  // Before/After compare slider
  await page.click('.dtab[data-dtab="overview"]'); await sleep(400);
  const cmp = await page.$('[data-compare]');
  if (cmp) { await cmp.click(); await sleep(500); ok(1, 'Before/After slider opens', await page.$('.compare input[type=range]'), ''); await shot('j1-compare'); }
  else ok(1, 'Before/After slider opens', true, 'no pair with both shots on this PR (n/a)');
  await page.keyboard.press('Escape'); await sleep(300);
  ok(1, 'Esc closes drawer', await page.evaluate(() => !document.getElementById('drawer').classList.contains('open')), '');
  // run drawer (log) and Claude session drawer
  const run = snap.runs.find(r => r.status === 'completed' && r.runners.length);
  if (run) {
    await page.evaluate(([r, id]) => openDrawer('run', r, String(id)), [run.repo, run.id]); await sleep(4000);
    const lg = await page.evaluate(() => (document.querySelector('pre.runlog')?.innerText || '').split('\n').length);
    ok(1, 'Run drawer shows log', lg > 5, `${lg} lines (${run.workflow})`); await shot('j1-run-log'); await page.keyboard.press('Escape');
  }
  // the newest Claude runs can be router-only runs (a bot comment: Claude never ran); use the newest one where Claude ran
  const cands = snap.runs.filter(r => /claude/i.test(r.workflow) && r.conclusion === 'success' && r.runners.length).slice(0, 6);
  for (const crun of cands) {
    await page.evaluate(([r, id]) => openDrawer('session', r, String(id)), [crun.repo, crun.id]);
    await page.waitForFunction(() => document.querySelectorAll('.cs-stat').length > 0 || /No Claude details|Waiting/.test(document.getElementById('dBody').innerText), null, { timeout: 60000 }).catch(() => {});
    const cs = await page.evaluate(() => ({ stats: [...document.querySelectorAll('.cs-stat')].map(x => x.innerText.replace(/\n/g, ': ')), tabs: [...document.querySelectorAll('.dtab')].map(t => t.textContent) }));
    await shot('j1-claude-session'); await page.keyboard.press('Escape');
    if (cs.stats.length >= 6 || crun === cands[cands.length - 1]) { ok(1, 'Claude session drawer', cs.stats.length >= 6, `run ${crun.id}: ` + cs.stats.slice(0, 4).join(' | ')); break; }
  }

  // ---------- Journey 2: quick fix / new feature ----------
  await page.evaluate(() => go('live')); await sleep(300);
  await page.keyboard.press('n'); await sleep(300);
  ok(2, 'N opens New task', await page.evaluate(() => document.getElementById('newTask').open), '');
  await page.click('#ntSubmit'); await sleep(200);
  ok(2, 'no app -> error', /Pick the app/.test(await page.textContent('#ntErr')), await page.textContent('#ntErr'));
  await page.click('[data-app="Book"]'); await page.fill('#ntTitle', 'ab'); await page.click('#ntSubmit'); await sleep(200);
  ok(2, 'short title -> error', /at least 4/.test(await page.textContent('#ntErr')), await page.textContent('#ntErr'));
  await page.click('#ntKind [data-k="Fix"]');
  await page.fill('#ntTitle', 'E2E check: do not create'); await page.fill('#ntText', 'Line one\nLine two');
  const prev = await page.textContent('#ntPreview');
  ok(2, 'preview shows app, type, title, details', /Book/.test(prev) && /Fix/.test(prev) && /E2E check/.test(prev) && /Line two/.test(prev), prev.replace(/\s+/g, ' '));
  await page.click('[data-app="Lapi"]'); await sleep(100);
  ok(2, 'Lapi note shown for Lapi', await page.isVisible('#ntLapi'), '');
  await shot('j2-newtask-form');
  await page.click('#ntSubmit'); await sleep(400);
  ok(2, 'confirm step shown', await page.evaluate(() => document.getElementById('askDlg').open), await page.textContent('#askTitle'));
  await shot('j2-newtask-confirm');
  await page.click('#askNo'); await sleep(300);
  ok(2, 'cancel returns to form', await page.evaluate(() => document.getElementById('newTask').open), '');
  await page.click('#ntCancel'); await sleep(200);
  const issue = snap.items.find(i => i.kind === 'issue');
  if (issue) {
    await page.evaluate(([r, n]) => openDrawer('issue', r, String(n)), [issue.repo, issue.number]);
    await page.waitForSelector('#startClaudeBtn', { timeout: 30000 }).catch(() => {});
    const has = await page.$('#startClaudeBtn');
    const closedNow = await page.evaluate(() => !!(dData && dData.state === 'closed'));
    ok(2, `Start Claude button on issue ${issue.repo} #${issue.number}`, has || closedNow, closedNow ? 'closed on GitHub since the snapshot: no button, correctly' : '');
    if (has) { await has.click(); await sleep(300); ok(2, 'Start Claude confirm', await page.evaluate(() => document.getElementById('askDlg').open), await page.textContent('#askTitle')); await shot('j2-start-claude-confirm'); await page.click('#askNo'); }
    await page.keyboard.press('Escape');
  }
  // watchdog card rendering (page-only sample: a task GitHub did not start)
  const wd = await page.evaluate(() => { const f = JSON.parse(JSON.stringify(lastFlows)); f.tasks = [{ id: null, issue: 99, repo: 'Book', workflow: 'New task', title: 'Sample: GitHub did not start this', link: { kind: 'Issue', number: 99, url: '#' }, runner: null, status: 'received', stage: 0, label: 'Not started', detail: "GitHub didn't start this after 3 minutes. Press Start Claude to retry (auto-retry is off)", failed: true, claude: true, claude_now: false, created_at: new Date().toISOString(), running_s: 200, watch: 'not_started', trigger: 'new task' }]; renderFlows(f); const t = document.querySelector('#tasks .task'); return t ? t.innerText.replace(/\s+/g, ' ') : ''; });
  ok(2, 'watchdog "not started" card renders', /didn't start this/.test(wd), wd);
  ok(2, 'no repeated text on the card', !/New task\s+new task/i.test(wd), '');
  await shot('j2-watchdog-card');
  await page.evaluate(() => { window.lastFlowsTxt = ''; loadFlows(); });

  // ---------- Journey 3: review and merge ----------
  const pr2 = snap.items.find(i => i.kind === 'pr' && !i.block) || pr;
  await page.evaluate(([r, n]) => openDrawer('pr', r, String(n)), [pr2.repo, pr2.number]);
  await page.waitForSelector('#cBtn', { timeout: 30000 });
  await page.fill('#cText', 'E2E test comment (blocked)'); await page.click('#cBtn'); await sleep(300);
  const cTitle = await page.textContent('#askTitle'), cText = await page.textContent('#askText');
  ok(3, 'Comment confirm shows the right PR', /Post this comment/.test(cTitle) && cText.includes(`#${pr2.number}`), cText.replace(/\s+/g, ' '));
  await page.click('#askNo'); await sleep(200);
  await page.click('#closeBtn'); await sleep(300);
  ok(3, 'Close confirm', (await page.textContent('#askTitle')).includes(`#${pr2.number}`), await page.textContent('#askTitle'));
  await page.click('#askNo'); await sleep(200);
  const mb = await page.$('#mergeBtn');
  const mDisabled = mb ? await mb.isDisabled() : null;
  if (mb && !mDisabled) { await mb.click(); await sleep(300); ok(3, 'Merge confirm', (await page.textContent('#askTitle')).includes(`#${pr2.number}`), await page.textContent('#askTitle')); await shot('j3-merge-confirm'); await page.click('#askNo'); }
  else ok(3, 'Merge button state', true, mb ? 'disabled: ' + await page.textContent('#mergeWhy') : 'no merge button');
  const blockedPr = snap.items.find(i => i.kind === 'pr' && i.block);
  if (blockedPr) { await page.evaluate(([r, n]) => openDrawer('pr', r, String(n)), [blockedPr.repo, blockedPr.number]); await page.waitForSelector('#mergeBtn', { timeout: 30000 }).catch(() => {});
    ok(3, `Merge disabled with reason (${blockedPr.repo} #${blockedPr.number})`, await page.evaluate(() => document.getElementById('mergeBtn')?.disabled && document.getElementById('mergeWhy').textContent.length > 5), await page.textContent('#mergeWhy').catch(() => '')); }
  await page.keyboard.press('Escape');

  // ---------- Journey 4: publish ----------
  await page.evaluate(() => go('live')); await sleep(300);
  const cards = await page.$$eval('#releases .rel', cs => cs.map(c => ({ repo: c.querySelector('.repo').textContent, why: c.querySelector('.why')?.textContent || '', pubDisabled: c.querySelector('[data-publish]').disabled })));
  for (const c of cards) ok(4, `card ${c.repo}`, c.pubDisabled ? c.why.length > 5 : true, `${c.pubDisabled ? 'disabled: ' + c.why : 'enabled'}`);
  ok(4, 'a card for each app with releases', cards.length === snap.releases.length && cards.length >= 4, `${cards.length} cards for ${snap.releases.length} apps: ` + cards.map(c => c.repo).join(', '));
  await page.$eval('#relPanel', e => e.scrollIntoView()); await shot('j4-release-cards');
  // enabled path with page-only data
  await page.evaluate(() => { window.render = () => {}; last.snapshot.releases = last.snapshot.releases.map(r => ({ ...r, on_main: true, has_promote: true, block: null, in_progress: false })); renderReleases(); });
  await page.click('[data-publish="Lapi"]');
  // the first Publish reads the app history before it asks (about 10 s when that is not cached), so wait for the question itself
  await page.waitForFunction(() => document.getElementById('askDlg').open && /Publish Lapi/.test(document.getElementById('askTitle').textContent), null, { timeout: 90000 }); await sleep(300);
  const lapiTxt = await page.innerHTML('#askText');
  ok(4, 'Lapi publish confirm has the Lapi rule', /Lapi rule: nothing deploys without Mani/.test(lapiTxt), '');
  ok(4, 'publish confirm shows commit and track', /Commit:/.test(lapiTxt) && /Track:/.test(lapiTxt), '');
  await shot('j4-lapi-confirm'); await page.click('#askNo'); await sleep(200);
  await page.selectOption('[data-track="muddy-paws-spa"]', 'alpha').catch(() => {});
  await page.click('[data-publish="muddy-paws-spa"]'); await page.waitForFunction(() => document.getElementById('askDlg').open && /muddy-paws-spa/.test(document.getElementById('askTitle').textContent), null, { timeout: 90000 }); await sleep(300);
  ok(4, 'alpha confirm says internal + alpha', /internal \+ alpha/i.test(await page.innerHTML('#askText')) && /Internal \+ Alpha/.test(await page.textContent('#askTitle')), await page.textContent('#askTitle'));
  await shot('j4-alpha-confirm'); await page.click('#askNo'); await sleep(200);
  await page.click('[data-promote="Book"]'); await sleep(300); await page.selectOption('#pmTo', 'production'); await page.click('#askYes'); await sleep(300);
  ok(4, 'production needs typed name (locked)', await page.isDisabled('#typedYes'), await page.textContent('#typedTitle'));
  await page.fill('#typedInput', 'Lapi'); ok(4, 'wrong name keeps it locked', await page.isDisabled('#typedYes'), '');
  await page.fill('#typedInput', 'Book'); ok(4, 'right name unlocks', !(await page.isDisabled('#typedYes')), '');
  await shot('j4-typed-gate'); await page.click('#typedNo');

  // ---------- Journey 5: neat and clean ----------
  await page.goto(URL); await page.waitForFunction(() => typeof last !== 'undefined' && last && last.snapshot, null, { timeout: 60000 }); await sleep(1500);
  await page.keyboard.press('Control+k'); await sleep(300);
  ok(5, 'Ctrl+K opens search', await page.evaluate(() => document.getElementById('palette').open), '');
  await page.keyboard.type('Lapi'); await sleep(200);
  ok(5, 'search finds items', (await page.$$('#palList .pal-item')).length > 0, (await page.$$('#palList .pal-item')).length + ' matches');
  await page.keyboard.press('Escape'); await sleep(200);
  ok(5, 'Esc closes search', !(await page.evaluate(() => document.getElementById('palette').open)), '');
  for (const [w, h, scheme] of [[1830, 1000, 'light'], [1830, 1000, 'dark'], [1366, 900, 'dark'], [1024, 900, 'light'], [390, 844, 'dark'], [390, 844, 'light']]) {
    await page.setViewportSize({ width: w, height: h }); await page.emulateMedia({ colorScheme: scheme }); await sleep(600);
    const lay = await page.evaluate(() => {
      const W = document.documentElement.clientWidth, sw = document.documentElement.scrollWidth;
      // text that overflows its own box (clipped) in the live hero, or boxes overlapping each other
      const over = [...document.querySelectorAll('.node, .task, .kpi, .rel, .row')].filter(e => e.offsetParent && e.scrollWidth > e.clientWidth + 2 && getComputedStyle(e).overflowX !== 'auto').map(e => e.className.split(' ')[0]);
      const boxes = [...document.querySelectorAll('.flow .node')].filter(e => e.offsetParent && !e.parentElement.closest('.node'))   /* a repo chip inside the GitHub node is not an overlap */.map(e => e.getBoundingClientRect());
      let overlap = 0; for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) { const a = boxes[i], b = boxes[j]; if (a.left < b.right - 2 && b.left < a.right - 2 && a.top < b.bottom - 2 && b.top < a.bottom - 2) overlap++; }
      // contrast of body text vs surface
      const c = getComputedStyle(document.querySelector('.panel')); return { W, sw, over: [...new Set(over)].slice(0, 6), overlap, fg: getComputedStyle(document.body).color, bg: c.backgroundColor };
    });
    ok(5, `layout ${w}px ${scheme}`, lay.sw <= lay.W && lay.overlap === 0, `scroll ${lay.sw}/${lay.W}, overlaps ${lay.overlap}, clipped: ${lay.over.join(',') || 'none'}`);
    const extra = await page.evaluate(() => {
      const top = document.querySelector('.top').getBoundingClientRect().height;
      const h1 = document.getElementById('viewTitle').getBoundingClientRect().height;
      const vs = document.getElementById('__vsBtn'); const pillVisible = vs && getComputedStyle(vs).display !== 'none';
      const firstTitle = document.querySelector('#reviewList .row .title'); const tw = firstTitle ? firstTitle.getBoundingClientRect().width : 0;
      const status = document.querySelector('#reviewList .row .c-age'); const statusVisible = status ? getComputedStyle(status).display !== 'none' : false;
      return { top: Math.round(top), h1: Math.round(h1), pillVisible, tw: Math.round(tw), statusVisible };
    });
    ok(5, `top bar one line, no floating pill (${w}px)`, (w <= 700 || extra.h1 < 40) && !extra.pillVisible, `top ${extra.top}px, title ${extra.h1}px, pill ${extra.pillVisible}`);
    if (w <= 1100 && w > 700) ok(5, `merge status visible in review list (${w}px)`, extra.statusVisible, '');
    if (w <= 700) ok(5, `review titles readable on phone`, extra.tw > 200, `title width ${extra.tw}px`);
    await shot(`j5-${w}-${scheme}`);
  }
  ok(5, 'no console errors', errors.filter(e => !/ERR_CONNECTION|favicon/.test(e)).length === 0, errors.slice(0, 3).join(' | ') || 'none');
  ok(0, 'safety: write calls blocked by the test', true, blocked.length ? blocked.join(' ; ') : 'none attempted');
  await browser.close();
  fs.writeFileSync(path.join(OUT, `${TAG}-results.json`), JSON.stringify(results, null, 1));
  for (const r of results) console.log(`${r.pass ? 'PASS' : 'FAIL'}  J${r.j}  ${r.name}${r.info ? '  —  ' + r.info : ''}`);
  console.log(`\n${results.filter(r => r.pass).length}/${results.length} passed`);
})().catch(e => { console.log('E2E CRASH: ' + e.message.slice(0, 900)); for (const r of results.slice(-4)) console.log('  last ok: ' + r.name); process.exit(1); });

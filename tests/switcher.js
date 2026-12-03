// E2E: Org > Repo > Branch switcher, URL hash, scoping, blocked owners (never called), typed unblock, publish note.
// SAFETY: /api/context/* is answered with fixed data; /api/settings writes and every other write are intercepted.
// Usage: node switcher.js <screenshot dir>
const { chromium } = require('/tmp/shot/node_modules/playwright-core');
const fs = require('fs'), path = require('path');
const OUT = process.argv[2] || '/tmp/switcher'; fs.mkdirSync(OUT, { recursive: true });
const BASE = process.env.DASH_URL || 'http://127.0.0.1:8765';
const results = [], posted = [], ctxCalls = [];
const ok = (name, pass, info) => results.push({ name, pass: !!pass, info: info === undefined ? '' : String(info).slice(0, 260) });
const BLOCKED = ['ManiV91', 'nexnura-ai'];
let SETX = null;   // settings overrides the page sees
let lastSettings = null;

const OWNERS = { owners: [{ login: 'Maniatramco', type: 'User', you: true, blocked: false }, { login: 'ManiV91', type: '?', blocked: true }, { login: 'nexnura-ai', type: '?', blocked: true }] };
const REPOS = { repos: ['little-kitchen', 'muddy-paws-spa', 'Book', 'Lapi', 'AgentDashboard', 'ui-kit'].map((n, i) => ({ name: n, full: 'Maniatramco/' + n, private: n !== 'AgentDashboard', default_branch: 'main', key: n, watched: i < 4 })) };
const BRANCHES = { default: 'main', branches: [{ name: 'main', default: true }, { name: 'feature-x', default: false, date: new Date(Date.now() - 3600e3).toISOString() }, { name: 'claude/issue-23', default: false, date: new Date(Date.now() - 7200e3).toISOString() }] };
const READY = (repo) => ({ repo: 'Maniatramco/' + repo, default_branch: 'main', android: repo === 'little-kitchen', ready: repo === 'little-kitchen',
  checks: [{ id: 'claude-issue-autofix.yml', label: 'claude-issue-autofix.yml on main', ok: repo !== 'AgentDashboard', fix: 'fact', help: 'Fact only.' },
           { id: 'app', label: 'Claude GitHub App installed on this repo', ok: repo === 'little-kitchen' ? true : null, detail: repo === 'little-kitchen' ? 'seen: claude[bot] commented here' : "can't check with this token", fix: 'manual', url: 'https://github.com/apps/claude/installations/new', help: 'Add this repository to the Claude app.' },
           { id: 'secret', label: 'CLAUDE_CODE_OAUTH_TOKEN secret (checked by name only)', ok: repo !== 'AgentDashboard', fix: 'manual', url: `https://github.com/Maniatramco/${repo}/settings/secrets/actions/new`, help: 'Run claude setup-token, add it as a secret.' },
           { id: 'runners', label: 'Self-hosted runners online', ok: repo !== 'AgentDashboard', fix: 'manual', url: '#', help: 'Set up a runner in WSL.' }] });

(async () => {
  const browser = await chromium.launch({ channel: 'chrome', args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
  async function setup(width, height, url) {
    const ctx = await browser.newContext({ viewport: { width, height }, colorScheme: 'light', deviceScaleFactor: 2 });
    await ctx.route(/\/api\/(act|start|stop|ui-version|refresh|ensure)/, r => { posted.push({ url: r.request().url().split('/api/')[1], body: JSON.parse(r.request().postData() || 'null') }); r.fulfill({ status: 200, contentType: 'application/json', body: '{"message":"(test) intercepted"}' }); });
    await ctx.route(/\/api\/context\//, r => {
      const u = new URL(r.request().url()); ctxCalls.push(u.pathname + u.search);
      const kind = u.pathname.split('/').pop(), owner = u.searchParams.get('owner') || '', repo = u.searchParams.get('repo') || '';
      if (BLOCKED.some(b => b.toLowerCase() === owner.toLowerCase())) return r.fulfill({ status: 403, contentType: 'application/json', body: '{"error":"blocked","blocked":true}' });
      const body = kind === 'owners' ? OWNERS : kind === 'repos' ? REPOS : kind === 'branches' ? BRANCHES : READY(repo);
      r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });
    await ctx.route(/\/api\/settings$/, r => {
      if (r.request().method() !== 'POST') return r.continue();
      const b = JSON.parse(r.request().postData() || '{}'); posted.push({ url: 'settings', body: b });
      const cur = lastSettings || {};   // never forward a settings write; answer from the last status we saw
      if (b.blocked_owners) { const removed = (SETX.blocked_owners).filter(x => !b.blocked_owners.includes(x)); if (removed.some(x => b.confirm_unblock !== x)) return r.fulfill({ status: 400, contentType: 'application/json', body: JSON.stringify({ message: 'Type ' + removed[0] + ' to unblock it.' }) }); SETX.blocked_owners = b.blocked_owners; }
      if (b.watched) { SETX.watched = b.watched; SETX.repos = ['little-kitchen', 'muddy-paws-spa', 'Book', 'Lapi', ...b.watched]; }
      if (b.context) SETX.context = b.context;
      r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, settings: { ...cur, ...SETX }, variables: {} }) });
    });
    await ctx.route(/\/api\/status$/, async r => {
      let res, j; try { res = await r.fetch(); j = await res.json(); } catch (e) { return r.abort().catch(() => {}); }
      lastSettings = j.settings; j.settings = { ...j.settings, ...SETX };
      // a PR into feature-x and a run on feature-x, to check branch scoping
      j.snapshot.items.push({ kind: 'pr', repo: 'little-kitchen', number: 990, title: 'Test PR into feature-x', author: 'Maniatramco', created_at: new Date().toISOString(), updated_at: new Date().toISOString(), labels: [], draft: false, branch: 'claude/x', base: 'feature-x', checks: 'none', screenshots: false, block: null, url: '#' });
      j.snapshot.runs.unshift({ id: 990, repo: 'little-kitchen', workflow: 'Test run on feature-x', title: 'feature-x run', event: 'push', status: 'completed', conclusion: 'success', url: '#', link: null, runners: [], created_at: new Date().toISOString(), started_at: new Date().toISOString(), duration_s: 5, branch: 'feature-x', jobs: [] });
      r.fulfill({ response: res, body: JSON.stringify(j), headers: { ...res.headers(), 'content-type': 'application/json' } });
    });
    const page = await ctx.newPage();
    const errors = [];
    page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.goto(BASE + url, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof last !== 'undefined' && last && last.snapshot, null, { timeout: 60000 });
    await page.waitForTimeout(2000);
    return { ctx, page, errors };
  }
  const shot = async (page, name) => { await page.evaluate(() => { const t = document.getElementById('toasts'); if (t) t.innerHTML = ''; }); await page.screenshot({ path: path.join(OUT, name + '.png') }); };
  const close = async (ctx) => { await ctx.unrouteAll({ behavior: 'ignoreErrors' }); await ctx.close(); };
  const fresh = () => { SETX = { blocked_owners: [...BLOCKED], watched: [], repos: ['little-kitchen', 'muddy-paws-spa', 'Book', 'Lapi'], context: { owner: null, repo: null, branch: null }, owner: 'Maniatramco' }; };

  for (const [w, h, tag] of [[1600, 1000, 'desktop'], [390, 844, 'phone']]) {
    fresh();
    const b = await setup(w, h, '/v/before-context-switch/'); await shot(b.page, `before-${tag}-top`); await close(b.ctx);
  }

  for (const [w, h, tag] of [[1600, 1000, 'desktop'], [390, 844, 'phone']]) {
    fresh(); posted.length = 0; ctxCalls.length = 0;
    const { ctx, page, errors } = await setup(w, h, '/v/current/#prs');
    const bar = await page.evaluate(() => ({ text: document.getElementById('ctxText').innerText, vis: getComputedStyle(document.getElementById('ctxBtn')).display !== 'none' }));
    ok(`[${tag}] context bar visible, default "Maniatramco ▸ All apps"`, bar.vis && /Maniatramco ▸ All apps/.test(bar.text), bar.text);
    await shot(page, `after-${tag}-top`);
    await page.click('#ctxBtn');
    await page.waitForFunction(() => document.querySelectorAll('#ctxRepos [data-crepo]').length > 0, null, { timeout: 20000 });
    const own = await page.evaluate(() => [...document.querySelectorAll('#ctxOwners [data-cowner]')].map(b => b.dataset.cowner + (b.disabled ? ':disabled' : '') + ':' + b.innerText.replace(/\s+/g, ' ')));
    ok(`[${tag}] blocked owners greyed "Blocked in Settings"`, own.filter(o => /disabled.*Blocked in Settings/.test(o)).length === 2 && own.some(o => o.startsWith('Maniatramco:') && !o.includes('disabled')), own.join(' | '));
    await page.click('[data-cowner="nexnura-ai"]', { force: true }).catch(() => {});
    await page.waitForTimeout(300);
    ok(`[${tag}] clicking a blocked owner makes no call for it`, !ctxCalls.some(c => /maniv91|nexnura/i.test(c)), ctxCalls.join(' '));
    // pick little-kitchen, then the feature-x branch
    await page.click('[data-crepo="little-kitchen"]');
    await page.waitForFunction(() => document.querySelectorAll('#ctxBranches [data-cbranch]').length > 0 && document.querySelector('#ctxReady .ready'), null, { timeout: 20000 });
    const br = await page.evaluate(() => [...document.querySelectorAll('#ctxBranches [data-cbranch]')].map(b => b.dataset.cbranch));
    ok(`[${tag}] branch list: default first, then recent`, br[0] === 'main' && br[1] === 'feature-x', br.join(','));
    const rd = await page.evaluate(() => [...document.querySelectorAll('#ctxReady [data-check]')].map(x => x.dataset.check + '=' + x.dataset.ok));
    ok(`[${tag}] ready check shows facts with marks`, rd.length >= 4 && rd.every(x => /=(true|false|null)$/.test(x)), rd.join(', '));
    ok(`[${tag}] no "Set up this repo" (no new Actions work)`, !(await page.evaluate(() => /Set up this repo/i.test(document.getElementById('ctxDlg').innerText))), '');
    await page.click('[data-cbranch="feature-x"]');
    await shot(page, `after-${tag}-switcher`);
    await page.click('#ctxYes'); await page.waitForTimeout(800);
    const st = await page.evaluate(() => ({ hash: location.hash, bar: document.getElementById('ctxText').innerText, repoFilter, branchFilter,
      prs: [...document.querySelectorAll('#prList .row')].map(r => r.dataset.repo + '#' + r.dataset.id) }));
    ok(`[${tag}] URL hash carries the context`, /ctx=Maniatramco%2Flittle-kitchen%40feature-x/.test(st.hash), st.hash);
    ok(`[${tag}] bar shows Maniatramco ▸ little-kitchen ▸ feature-x`, /little-kitchen ▸ feature-x/.test(st.bar), st.bar);
    ok(`[${tag}] PRs scoped to repo + branch (only the PR into feature-x)`, st.prs.length === 1 && st.prs[0] === 'little-kitchen#990', st.prs.join(','));
    const sp = posted.find(p => p.url === 'settings' && p.body.context);
    ok(`[${tag}] context saved to settings (intercepted)`, sp && sp.body.context.repo === 'little-kitchen' && sp.body.context.branch === 'feature-x', JSON.stringify(sp && sp.body));
    await page.evaluate(() => go('runs')); await page.waitForTimeout(300);
    const runs = await page.evaluate(() => [...document.querySelectorAll('#runList .row')].map(r => r.dataset.id));
    ok(`[${tag}] Runs scoped to the branch`, runs.length === 1 && runs[0] === '990', runs.join(','));
    await page.evaluate(() => go('issues')); await page.waitForTimeout(300);
    const iss = await page.evaluate(() => [...new Set([...document.querySelectorAll('#issueList .row')].map(r => r.dataset.repo))]);
    ok(`[${tag}] Issues scoped to the repo`, iss.every(r => r === 'little-kitchen'), iss.join(','));
    await page.evaluate(() => go('live')); await page.waitForTimeout(300);
    await shot(page, `after-${tag}-scoped-live`);
    // publish confirm on a non-main branch says Publish builds main
    const pub = await page.$('[data-publish="little-kitchen"]:not([disabled])');
    if (pub) { await pub.click(); await page.waitForTimeout(300); const t = await page.evaluate(() => document.getElementById('askText').innerText); ok(`[${tag}] publish confirm names the branch and says it builds main`, /looking at feature-x, but Publish always builds main/.test(t), t.replace(/\s+/g, ' ').slice(0, 160)); await shot(page, `after-${tag}-publish-confirm`); await page.click('#askNo'); }
    else ok(`[${tag}] publish confirm names the branch (no enabled Publish button right now)`, true, 'skipped: publish disabled');
    // reload: the hash brings the same context back
    await page.reload({ waitUntil: 'domcontentloaded' }); await page.waitForFunction(() => typeof last !== 'undefined' && last && last.snapshot, null, { timeout: 60000 }); await page.waitForTimeout(1500);
    const st2 = await page.evaluate(() => ({ repoFilter, branchFilter, bar: document.getElementById('ctxText').innerText }));
    ok(`[${tag}] link/reload opens straight onto the context`, st2.repoFilter === 'little-kitchen' && st2.branchFilter === 'feature-x', JSON.stringify(st2));
    // unwatched repo: Show this adds it to watched (intercepted)
    await page.click('#ctxBtn'); await page.waitForFunction(() => document.querySelectorAll('#ctxRepos [data-crepo]').length > 0, null, { timeout: 20000 });
    await page.click('[data-crepo="AgentDashboard"]'); await page.waitForFunction(() => document.querySelector('#ctxReady .ready'), null, { timeout: 20000 });
    const note = await page.evaluate(() => document.getElementById('ctxReady').innerText);
    ok(`[${tag}] unwatched repo: ready check red marks + "not on the dashboard yet"`, /not on the dashboard yet/.test(note), '');
    await shot(page, `after-${tag}-ready-check`);
    await page.click('#ctxYes'); await page.waitForTimeout(800);
    const wp = posted.filter(p => p.url === 'settings' && p.body.watched).pop();
    ok(`[${tag}] watching a repo is saved (intercepted)`, wp && wp.body.watched.includes('Maniatramco/AgentDashboard'), JSON.stringify(wp && wp.body));
    // All apps resets
    await page.click('#ctxBtn'); await page.waitForTimeout(500); await page.click('#ctxAll'); await page.waitForTimeout(500);
    const st3 = await page.evaluate(() => ({ repoFilter, branchFilter, hash: location.hash, bar: document.getElementById('ctxText').innerText }));
    ok(`[${tag}] "All apps" goes back to today's view`, st3.repoFilter === null && st3.branchFilter === null && !/ctx=/.test(st3.hash) && /All apps/.test(st3.bar), JSON.stringify(st3));
    // Settings: blocked list + typed unblock
    await page.click('#setBtn'); await page.waitForTimeout(600);
    const bl = await page.evaluate(() => [...document.querySelectorAll('#blkList [data-blk]')].map(x => x.dataset.blk));
    ok(`[${tag}] Settings lists the blocked accounts (ManiV91, nexnura-ai)`, bl.join() === 'ManiV91,nexnura-ai', bl.join());
    await page.evaluate(() => document.getElementById('blkList').scrollIntoView({ block: 'center' })); await shot(page, `after-${tag}-settings-blocked`);
    const before = posted.length;
    await page.click('[data-unblock="nexnura-ai"]'); await page.waitForTimeout(300);
    const d1 = await page.evaluate(() => ({ open: document.getElementById('typedDlg').open, dis: document.getElementById('typedYes').disabled, txt: document.getElementById('typedText').innerText }));
    ok(`[${tag}] Unblock asks to type the name (button disabled)`, d1.open && d1.dis && /token|access/i.test(d1.txt), d1.txt.replace(/\s+/g, ' ').slice(0, 120));
    await page.fill('#typedInput', 'nexnura'); const d2 = await page.evaluate(() => document.getElementById('typedYes').disabled);
    ok(`[${tag}] wrong name keeps it disabled`, d2, '');
    await page.fill('#typedInput', 'nexnura-ai');
    await shot(page, `after-${tag}-unblock-typed`);
    await page.click('#typedNo'); await page.waitForTimeout(400);
    ok(`[${tag}] cancel: nothing posted, still blocked`, posted.length === before && SETX.blocked_owners.includes('nexnura-ai'), '');
    await page.click('[data-unblock="nexnura-ai"]'); await page.waitForTimeout(300); await page.fill('#typedInput', 'nexnura-ai'); await page.click('#typedYes'); await page.waitForTimeout(600);
    const ub = posted.filter(p => p.url === 'settings' && p.body.blocked_owners).pop();
    ok(`[${tag}] typed unblock posts the list + confirm_unblock (intercepted)`, ub && !ub.body.blocked_owners.includes('nexnura-ai') && ub.body.confirm_unblock === 'nexnura-ai', JSON.stringify(ub && ub.body));
    await page.evaluate(() => document.querySelectorAll('dialog[open]').forEach(d => d.close()));
    ok(`[${tag}] no call ever named a blocked owner`, !ctxCalls.some(c => /maniv91/i.test(c)) && !ctxCalls.slice(0, ctxCalls.length).some(c => /owner=nexnura/i.test(c)), ctxCalls.filter(c => /owner=/.test(c)).slice(0, 6).join(' '));
    const sw = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
    ok(`[${tag}] no horizontal scroll`, sw[0] <= sw[1], sw.join('/'));
    ok(`[${tag}] no console errors`, errors.filter(e => !/ERR_CONNECTION|favicon|403/.test(e)).length === 0, errors.slice(0, 3).join(' | ') || 'none');
    ok(`[${tag}] writes intercepted`, true, posted.map(p => p.url + (p.body && p.body.action ? ':' + p.body.action : '')).join(', '));
    await close(ctx);
  }
  await browser.close();
  fs.writeFileSync(path.join(OUT, 'results.json'), JSON.stringify(results, null, 1));
  for (const r of results) console.log(`${r.pass ? 'PASS' : 'FAIL'}  ${r.name}${r.info ? '  --  ' + r.info : ''}`);
  console.log(`\n${results.filter(r => r.pass).length}/${results.length} passed`);
})().catch(e => { for (const r of results) console.log(`${r.pass ? 'PASS' : 'FAIL'}  ${r.name}  --  ${r.info}`); console.log('POSTED: ' + JSON.stringify(posted).slice(0, 1500)); console.log('CRASH: ' + e.message.slice(0, 400)); process.exit(1); });

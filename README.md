# AgentDashboard (Workshop)

Mani's Workshop dashboard: apps, live Claude tasks, pull requests, issues, self-hosted runners and Play Store releases, in one page.

| | Where |
|---|---|
| **Cloud (use from anywhere)** | https://130-210-33-235.sslip.io — sign in with GitHub, only `Maniatramco` is allowed |
| **Local (on the PC)** | http://127.0.0.1:8765 — runs from `C:\Users\Laya\GitHubRunners\dashboard` |

<p>
  <img src="docs/screenshots/cloud-dashboard-live.jpg" alt="Workshop dashboard on a desktop browser" width="640">
  <img src="docs/screenshots/cloud-dashboard-phone.jpg" alt="Workshop dashboard on a phone" width="200">
</p>

## How it works

```
Your browser ──HTTPS──▶ Oracle Cloud VM (Always Free, Caddy) ──▶ app/cloud_app.py ──▶ GitHub API
                                                                    ▲
Your PC: pc_agent.py (hidden, starts at logon) ──HTTPS──────────────┘
         sends runner / WSL / PC status and live logs, runs Start / Stop runners
```

- **Only the website runs in the cloud.** Runners, builds, Claude jobs and screenshots stay on the PC, exactly as before.
- GitHub data (PRs, issues, runs, merge, close, comment, New task, Publish app) comes straight from GitHub.
- PC data (runners, WSL, CPU/RAM, live logs) comes from the PC agent. When the PC is off, the site still works for everything GitHub-related; the PC parts show as offline.

## Repository layout

| Folder | What's in it |
|---|---|
| `app/` | The dashboard. `server.py` + `index.html` are the same files the PC runs. `versions/` holds the switchable designs (top bar **Version**). `cloud_app.py` wraps `server.py` for the cloud: GitHub sign-in, PC data from the agent. |
| `pc/` | `pc_agent.py` (links the PC to the cloud site), `Setup Workshop Cloud.bat` + `Setup-Cloud.ps1` (one-time setup), `StartCloudAgent.vbs` (starts the agent hidden). |
| `deploy/` | How the VM is built: `create-vm.sh` (run in OCI Cloud Shell), `user-data.sh` (first-boot setup), `deploy.py` (receives deploys). |
| `tests/` | Unit tests (no network, no WSL): `python3 tests/gate_test.py`, `agent_test.py`, `queue_test.py`, `autoupdate_test.py`, `test_context.py`, `test_stages.py` (replays recorded real logs from `tests/fixtures/`). `e2e.js`: headless end-to-end check of the dashboard page on the PC. |
| `.github/workflows/deploy.yml` | Auto-deploy to the VM on merge to `main`. |

## Changing the design (UX/UI)

1. Make a branch and change `app/index.html` (styles and layout) or `app/server.py` (data and actions).
2. Open a pull request and review it.
3. **Merge to `main`.** The **Deploy to Oracle Cloud** workflow checks the Python compiles, uploads `app/` to the VM, restarts the site and checks it answers. It takes about 30 seconds.
4. To undo: revert the commit and merge, or switch designs with **Version** for the ones kept in `app/versions/`.

Only changes under `app/` (or the workflow itself) trigger a deploy; README and docs changes don't. You can also run it by hand: **Actions → Deploy to Oracle Cloud → Run workflow**.

**No secrets are stored for deploys.** The workflow asks GitHub for a signed OIDC token, and the VM only accepts uploads whose token says repository `Maniatramco/AgentDashboard`, branch `main`.

> The local copy on the PC (127.0.0.1:8765) is not updated by this repo. Copy `app/server.py` and `app/index.html` to `C:\Users\Laya\GitHubRunners\dashboard` if you want the PC to match.

## Merge gate (no GitHub Actions)

The dashboard only merges a PR when two checks are green on the PR's current commit. Both run on Mani's PC in WSL (`app/gate.py`, started by `server.py`), not in GitHub Actions:

- **ci-ok**: checks out the commit in `~/workshop-gate` and runs the app's build and tests. Capacitor apps: npm ci, lint/typecheck/test if present, build, `cap sync android`, `gradlew assembleDebug`. Flutter: pub get, analyze, test, `build apk --debug`. It fails if the PR changes signing files or `.workshop/`. A repo can have its own recipe in `.workshop/gate.sh`, read from main so a PR can't change its own gate.
- **ai-review**: Claude Code (`claude -p`, read-only tools) reviews the diff and returns a pass/block verdict. It blocks on any verified critical or high issue, and no verdict counts as a block. When the PR says `Fixes #N` and that issue has an approved `## Task plan`, the review also checks the PR against the plan: a missing or half-done change from the plan blocks.
- **screenshots**: when a PR changes screen code (`src/`, `lib/`, `.jsx`, `.css`, `.dart` ...), it must add phone-size screenshots (`.github/pr-screenshots/`) that are real images (not blank, not tiny, after not identical to before) and are shown in the PR description or a comment. PRs that change no screens pass. This uses the GitHub API only, so it takes seconds and needs no WSL.

If Claude's usage limit is reached, the review reports an error that says when it will run again, and the PC re-checks by itself after the reset. Claude tasks (plan, build, @claude) pause and resume by themselves at the reset time instead of failing. A build only counts as done when GitHub shows its PR; then the screenshots check runs at once, and if screenshots are missing Claude is asked once, on the PR, to add them.

Results are posted to GitHub as commit statuses, so they show on the PR on GitHub too. The PC checks open PRs every minute, one at a time, and also runs ci-ok on the latest commit of main. If main has moved on, the Merge button first updates the PR with main and waits for fresh checks, then merges with the exact commit pinned. Logs: `app/gate-logs/`.

Setup on the PC: Claude Code in WSL (`npm i -g @anthropic-ai/claude-code`, or it falls back to npx), and the Max token from `claude setup-token` in `~/.workshop/claude-token` in WSL (or `CLAUDE_CODE_OAUTH_TOKEN` in Windows). Turn the gate off with `WORKSHOP_GATE=0`.

## Claude tasks on the PC (no GitHub Actions)

`app/agent.py` (started by `server.py`) replaces the workflows `claude-issue-autofix.yml` and `claude-mention.yml`. Every 30 seconds it reads new issues, label changes and comments from GitHub and uses the same rules as the old `claude_route.py`:

- **New issue, or the `claude` label** (from the owner or a collaborator): Claude plans first, read-only, and posts `## Task plan`. The issue gets `needs-approval`. With plan mode off, it builds right after the plan.
- **`approved` label, `/approve` or Approve & build**: Claude builds on `claude/issue-N`, takes Before/After screenshots and opens a PR. Any other comment on a waiting plan makes Claude revise it.
- **`@claude` in a comment** on an issue or PR, or in a PR line comment: Claude does what it asks. On a PR it pushes to the PR's branch.

Jobs run one at a time in WSL (`~/workshop-agent`) with `claude -p` and your Max token (the same `~/.workshop/claude-token` the merge gate uses). They share one lock with the merge gate, so the PC never runs two heavy jobs at once. Commits are by `Claude <noreply@anthropic.com>`; comments and PRs appear under the dashboard's GitHub account. Every comment Claude posts ends with a hidden `<!-- workshop-agent -->` marker so it never triggers itself. The Live view shows each job's real stage from its log in `app/agent-logs/`. State is in `app/agent-state.json`, and `GET /api/agent` shows it. Turn it off with `WORKSHOP_AGENT=0`.

**Switch-over per repo:** a repo is handled here only once its default branch no longer has the matching workflow file. Until then, GitHub Actions handles it, so the two never answer the same event. Line-level PR reviews (the "Submit review" body) aren't read yet; write `@claude` in a comment instead.

## Sign-in and security

- Sign-in is a GitHub OAuth app called **Workshop dashboard** (GitHub → Settings → Developer settings → OAuth Apps). Callback: `https://130-210-33-235.sslip.io/oauth/callback`. Anyone other than `Maniatramco` gets "This workshop is private."
- Sessions last 30 days (secure, HTTP-only cookie). **Sign out:** open `/logout`.
- Without signing in, every page redirects to the sign-in page and every API returns 401.
- HTTPS certificate is automatic (Let's Encrypt via Caddy on an `sslip.io` name for the VM's IP).
- The PC agent proves it's yours with the PC's own GitHub login (`gh`, Maniatramco); the site checks it with GitHub. That same token is what the site uses to call GitHub. It's kept on the VM in `/opt/workshop/data` (readable only by the service).

## PC setup (already done once)

1. In the OAuth app page on GitHub, **Generate a new client secret** and copy it.
2. Double-click `C:\Users\Laya\GitHubRunners\Setup Workshop Cloud.bat`, paste the Client ID and the secret.
3. Done. The agent runs hidden and starts at every logon (Startup shortcut **Workshop cloud link**). Closing the setup window is safe.

Re-run the setup only if you make a new client secret. The agent log is `C:\Users\Laya\GitHubRunners\dashboard\pc_agent.log`.

## The server (Oracle Cloud, tenancy maniatramco, Mumbai)

| | |
|---|---|
| VM | `workshop-dashboard`, **VM.Standard.E2.1.Micro** (Always Free: 1 OCPU, 1 GB), Ubuntu 24.04, ~47 GB boot disk |
| Network | `workshop-subnet` (10.42.20.0/24) in `ags-aegis-vcn`, security list `workshop-sl` (ports 443, 80, 22), route table `workshop-rt` |
| Services | `caddy` (HTTPS), `workshop` (the site, 127.0.0.1:8765), `workshop-deploy` (deploy receiver, 127.0.0.1:8081) |
| Files | `/opt/workshop/app` (deployed code), `/opt/workshop/data` (sign-in settings, token), `/opt/workshop/deploy.py` |
| SSH | Key is in OCI Cloud Shell: `ssh -i ~/.ssh/workshop ubuntu@130.210.33.235` |

**Free limits:** the account is Always Free only (trial ended), so it can't create paid resources. This VM uses the AMD micro allowance (1 of 2). Block storage is about 197 of the free 200 GB with Lapi's volumes.

## Troubleshooting

| You see | Do this |
|---|---|
| "Waiting for your PC to connect" | Normal for ~30 s after the PC starts. If it stays, check `pc_agent.log`, or run `StartCloudAgent.vbs`. |
| Runners / PC health show offline | PC is off or asleep. GitHub features still work. |
| "Almost ready. Finish the setup on your PC" | Sign-in settings are missing: run `Setup Workshop Cloud.bat`. |
| Deploy workflow failed | Open the run in Actions. "Upload to the VM" failing usually means the VM is down: check it in the OCI console (Compute → Instances). |
| Site down after a VM restart | Services start automatically. In Cloud Shell: `ssh -i ~/.ssh/workshop ubuntu@130.210.33.235 'systemctl status workshop caddy'`. |

If the VM is ever recreated it gets a new public IP, so the URL changes: update `SITE` in `deploy.yml`, the OAuth app URLs and `url` in the PC's `cloud.json`.

## Android app (Google Play, private)

`android/` is a tiny Trusted Web Activity: the Play app "Workshop" (`com.maniatramco.workshop`) opens
the cloud dashboard full screen in Chrome, so sign-in and every dashboard change work without an app update.

- **Build + publish:** `.github/workflows/android-app.yml` runs on GitHub's free runners. Pull requests only build; a merge to main that changes `android/` builds, signs and publishes to Play internal testing automatically.
  Secrets are added once with `pc/Add-Workshop-Play-Secrets.ps1`.
- **Upload key:** `workshop-upload.jks` is kept only in the project's private files and in the repo secret, never in the code.
- **Full screen check:** the site serves `/.well-known/assetlinks.json` (from `app/static/assetlinks.json`, public).
  It must list the SHA-256 of the upload key **and** of Play's app signing key (Play Console > Test and release >
  App integrity). Without a match the app still works but shows a small address bar.
- **New address:** if the VM's IP (and so the sslip.io address) changes, build with `-PsiteHost=<new host>`.

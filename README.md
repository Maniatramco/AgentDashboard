# AgentDashboard (Workshop)

Mani's Workshop dashboard: apps, live Claude tasks, pull requests, issues, runners and Play Store releases.

- **Live (cloud):** https://130-210-33-235.sslip.io — sign in with GitHub (only `Maniatramco` is allowed).
- **Local (PC):** http://127.0.0.1:8765 — unchanged, runs from `C:\Users\Laya\GitHubRunners\dashboard`.

## How it fits together

```
Browser ──HTTPS──> Oracle Cloud VM (Always Free, Caddy) ──> app/cloud_app.py ──> GitHub API
                                                          ▲
Mani's PC: pc/pc_agent.py ──HTTPS (gh token)──────────────┘  runner/WSL status, live logs, start/stop
```

Runners, builds, Claude jobs and screenshots stay on the PC. Only the website runs in the cloud.

| Folder | What |
|---|---|
| `app/` | The dashboard. `server.py` + `index.html` are the same files the PC runs; `versions/` are the switchable designs; `cloud_app.py` wraps `server.py` for the cloud (GitHub sign-in, PC data from the agent). |
| `pc/` | `pc_agent.py` links the PC to the cloud copy. `Setup-Cloud.ps1` installs it (asks for the GitHub OAuth app's Client ID and secret once). |
| `deploy/` | How the VM was made: `create-vm.sh` (OCI Cloud Shell) and `user-data.sh` + `deploy.py` (VM setup and deploy receiver). |
| `tests/` | Headless end-to-end check of the dashboard page. |

## Changing the design

1. Change `app/index.html` (or `app/server.py`) in a branch and open a pull request.
2. Merge to `main`. The **Deploy to Oracle Cloud** workflow uploads `app/` to the VM and checks the site answers (about 30 seconds).
3. To go back, revert the commit (or use the dashboard's **Version** switcher for designs kept in `app/versions/`).

The deploy uses no stored secrets: the VM only accepts uploads signed by GitHub for this repository's `main` branch.

## Free limits

The VM is `VM.Standard.E2.1.Micro` (Always Free) with the default ~47 GB disk. The tenancy is Always Free only, so it cannot create paid resources.

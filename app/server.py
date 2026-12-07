"""GitHub Runners dashboard - local web server (127.0.0.1 only).

Shows the self-hosted runners in WSL (Ubuntu), their jobs, recent workflow runs and PC load.
GitHub is queried with the Maniatramco account via `gh auth token --user Maniatramco`;
the token stays in this process's memory and is never sent to the page or written to disk.
"""
import base64
import ctypes
import json
import re
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST, PORT = "127.0.0.1", int(os.environ.get("WORKSHOP_PORT") or 8765)   # tests run a throwaway copy on another port
OWNER = "Maniatramco"
REPOS = ["little-kitchen", "muddy-paws-spa", "Book", "Lapi"]   # Maniatramco's apps; more are added from Settings ("watched")
CORE_REPOS = list(REPOS)
DEFAULT_BLOCKED = ["ManiV91", "nexnura-ai"]


def full(repo):
    """owner/name for a repo key: "Book" -> "Maniatramco/Book", "acme/app" stays."""
    return repo if "/" in repo else f"{OWNER}/{repo}"


def owner_of(repo):
    return full(repo).split("/", 1)[0]


class BlockedOwner(Exception):
    pass


def blocked_owners():
    try:
        # SETTINGS_FILE is defined further down (the cloud copy points it at its data folder)
        with open(globals().get("SETTINGS_FILE") or os.path.join(HERE, "settings.json"), encoding="utf-8") as f:
            v = json.load(f).get("blocked_owners")
        return [str(x) for x in v] if isinstance(v, list) else list(DEFAULT_BLOCKED)
    except Exception:  # noqa: BLE001
        return list(DEFAULT_BLOCKED)


_BLOCK_RE = re.compile(r"^(?:repos|orgs|users)/([^/?]+)", re.I)


def guard_path(path):
    """Never call GitHub for a blocked account or org (Settings > Blocked accounts and orgs)."""
    m = _BLOCK_RE.match(path.lstrip("/"))
    if m and m.group(1).lower() in {b.lower() for b in blocked_owners()}:
        raise BlockedOwner(f"{m.group(1)} is blocked in Settings")
DISTRO = "Ubuntu"
REFRESH_SECONDS = 12
HERE = os.path.dirname(os.path.abspath(__file__))
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

SERVER_VERSION = str(int(os.path.getmtime(os.path.join(HERE, "index.html"))))  # page reloads itself when this changes
pool = ThreadPoolExecutor(max_workers=16)
state_lock = threading.Lock()
state = {"snapshot": None, "action": None, "action_msg": "", "action_started": None}
wake = threading.Event()
job_cache = {}     # run id -> jobs list (only for completed runs)
issue_cache = {}   # repo -> (fetched_at, {title: {...}})


# ---------------------------------------------------------------- helpers
def run(args, timeout=30, text=True):
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
        out = p.stdout
        if text:
            out = out.decode("utf-16-le" if out[1:2] == b"\x00" else "utf-8", "replace")
        return p.returncode, out
    except Exception as e:  # noqa: BLE001
        return 1, "" if text else b""


def gh_token():
    code, out = run(["gh", "auth", "token", "--user", OWNER], timeout=15)
    return out.strip() if code == 0 else None


_etag_cache = {}   # (path, accept) -> (etag, data); 304 answers don't count against the API rate limit
_etag_lock = threading.Lock()


def gh_get(path, token, accept="application/vnd.github+json"):
    guard_path(path)
    key = (path, accept)
    headers = {"Authorization": "Bearer " + token, "Accept": accept,
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "local-runners-dashboard"}
    with _etag_lock:
        cached = _etag_cache.get(key)
    if cached:
        headers["If-None-Match"] = cached[0]
    req = urllib.request.Request("https://api.github.com/" + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read())
            etag = r.headers.get("ETag")
            if etag:
                with _etag_lock:
                    _etag_cache[key] = (etag, data)
            return data
    except urllib.error.HTTPError as e:
        if e.code == 304 and cached:
            return cached[1]
        raise


def gh_send(method, path, token, body=None):
    """Write call (merge / close / comment / delete branch). Returns (status, json)."""
    try:
        guard_path(path)
    except BlockedOwner as e:
        return 403, {"message": str(e)}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        "https://api.github.com/" + path, data=data, method=method,
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "local-runners-dashboard",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:  # noqa: BLE001
            return e.code, {"message": str(e)}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def gh_job_log(repo, job_id, token):
    """Text log of a finished job (GitHub redirects to a signed URL; fetch that without our token)."""
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(f"https://api.github.com/repos/{full(repo)}/actions/jobs/{job_id}/logs",
                                 headers={"Authorization": "Bearer " + token, "User-Agent": "local-runners-dashboard"})
    try:
        opener.open(req, timeout=20)
        return ""
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
        if not loc:
            return ""
    with urllib.request.urlopen(urllib.request.Request(loc, headers={"User-Agent": "local-runners-dashboard"}),
                                timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def wsl_running():
    code, out = run(["wsl.exe", "-l", "--running", "-q"], timeout=15)
    return any(line.strip().replace("\x00", "") == DISTRO for line in out.splitlines())


def keepalive_pids():
    code, out = run(["powershell", "-NoProfile", "-Command",
                     "Get-CimInstance Win32_Process -Filter \"Name='wsl.exe'\" | "
                     "Where-Object { $_.CommandLine -match 'sleep infinity' } | ForEach-Object { $_.ProcessId }"],
                    timeout=20)
    return [int(x) for x in out.split() if x.isdigit()]


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


# ---------------------------------------------------------------- PC stats
class MEMSTAT(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


_last_cpu = None


def cpu_percent():
    global _last_cpu
    idle, kern, user = (ctypes.c_ulonglong() for _ in range(3))
    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
    now = (idle.value, kern.value + user.value)
    pct = None
    if _last_cpu:
        di, dt = now[0] - _last_cpu[0], now[1] - _last_cpu[1]
        pct = round(100 * (dt - di) / dt, 1) if dt else 0
    _last_cpu = now
    return pct


def pc_stats(wsl_up):
    m = MEMSTAT(); m.dwLength = ctypes.sizeof(MEMSTAT)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    du = shutil.disk_usage("C:\\")
    stats = {
        "cpu_percent": cpu_percent(), "cpu_count": os.cpu_count(),
        "win_ram_total": m.ullTotalPhys, "win_ram_used": m.ullTotalPhys - m.ullAvailPhys,
        "disk_total": du.total, "disk_used": du.used,
        "wsl": None,
    }
    if wsl_up:
        code, out = run(["wsl.exe", "-d", DISTRO, "--exec", "sh", "-c",
                         "cat /proc/loadavg; free -b | sed -n 2p; df -B1 / | sed -n 2p; nproc"], timeout=15)
        try:
            lines = out.strip().splitlines()
            load = float(lines[0].split()[0])
            mem = lines[1].split(); disk = lines[2].split()
            stats["wsl"] = {"load1": load, "cpus": int(lines[3]),
                            "ram_total": int(mem[1]), "ram_used": int(mem[1]) - int(mem[6]),
                            "disk_total": int(disk[1]), "disk_used": int(disk[2])}
        except Exception:  # noqa: BLE001
            pass
    return stats


def service_states(wsl_up):
    if not wsl_up:
        return {}
    code, out = run(["wsl.exe", "-d", DISTRO, "--exec", "bash", "-c",
                     "for u in /etc/systemd/system/actions.runner.*.service; do n=$(basename $u .service); "
                     "echo ${n##*.}=$(systemctl is-active $n); done"], timeout=15)
    res = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.strip().split("=", 1)
            res[k] = v
    return res


# ---------------------------------------------------------------- GitHub data
def repo_issues(repo, token):
    cached = issue_cache.get(repo)
    if cached and time.time() - cached[0] < 60:
        return cached[1]
    items = gh_get(f"repos/{full(repo)}/issues?state=all&per_page=50", token)
    by_title = {}
    for it in items:
        by_title.setdefault(it["title"], {"number": it["number"], "url": it["html_url"],
                                          "kind": "PR" if "pull_request" in it else "Issue"})
    # the issue list can lag behind (e.g. during GitHub incidents); issue events are current
    try:
        for ev in gh_get(f"repos/{full(repo)}/issues/events?per_page=100", token):
            it = ev.get("issue") or {}
            if it.get("title") and it["title"] not in by_title:
                by_title[it["title"]] = {"number": it["number"], "url": it["html_url"],
                                         "kind": "PR" if "pull_request" in it else "Issue"}
    except Exception:  # noqa: BLE001
        pass
    issue_cache[repo] = (time.time(), by_title)
    return by_title


def run_jobs(repo, run_obj, token):
    rid = run_obj["id"]
    if rid in job_cache:
        return job_cache[rid]
    jobs = gh_get(f"repos/{full(repo)}/actions/runs/{rid}/jobs?per_page=20", token).get("jobs", [])
    slim = [{"name": j["name"], "status": j["status"], "conclusion": j["conclusion"],
             "runner": j.get("runner_name"), "labels": j.get("labels") or [], "started_at": j.get("started_at"),
             "completed_at": j.get("completed_at"), "url": j.get("html_url"),
             "steps": [{"name": s["name"], "status": s["status"], "conclusion": s["conclusion"],
                        "started_at": s.get("started_at"), "completed_at": s.get("completed_at")}
                       for s in j.get("steps", [])]} for j in jobs]
    if run_obj["status"] == "completed":
        job_cache[rid] = slim
    return slim


def repo_data(repo, token):
    runners = gh_get(f"repos/{full(repo)}/actions/runners", token).get("runners", [])
    runs = gh_get(f"repos/{full(repo)}/actions/runs?per_page=20", token).get("workflow_runs", [])
    try:
        issues = repo_issues(repo, token)
    except Exception:  # noqa: BLE001
        issues = {}
    return repo, runners, runs, issues


_gh_status = {"at": 0, "data": None}


def github_status():
    """Actions / Webhooks / Issues status from githubstatus.com (cached 60 s)."""
    if time.time() - _gh_status["at"] < 60 and _gh_status["data"] is not None:
        return _gh_status["data"]
    try:
        req = urllib.request.Request("https://www.githubstatus.com/api/v2/components.json",
                                     headers={"User-Agent": "local-runners-dashboard"})
        with urllib.request.urlopen(req, timeout=10) as r:
            comps = json.loads(r.read()).get("components", [])
        data = [{"name": c["name"], "status": c["status"]} for c in comps
                if c["name"] in ("Actions", "Webhooks", "Issues", "API Requests")]
    except Exception:  # noqa: BLE001
        data = _gh_status["data"] or []
    _gh_status.update(at=time.time(), data=data)
    return data


def build_snapshot():
    t0 = time.time()
    status_f = pool.submit(github_status)
    wsl_up_f = pool.submit(wsl_running)
    token = gh_token()
    wsl_up = wsl_up_f.result()
    svc_f = pool.submit(service_states, wsl_up)
    pc_f = pool.submit(pc_stats, wsl_up)
    snap = {"generated_at": datetime.now(timezone.utc).isoformat(), "wsl_up": wsl_up,
            "error": None, "runners": [], "runs": [], "pc": None}
    if not token:
        snap["error"] = f"gh is not logged in as {OWNER}"
    else:
        results = []
        errors = []
        for f in [pool.submit(repo_data, r, token) for r in REPOS]:
            try:
                results.append(f.result())
            except Exception as e:  # noqa: BLE001
                errors.append(str(e))
        if errors:
            snap["error"] = "Some GitHub requests failed: " + "; ".join(errors[:2])

        all_runs = []
        for repo, runners, runs, issues in results:
            for rn in runners:
                snap["runners"].append({"repo": repo, "name": rn["name"], "status": rn["status"],
                                        "busy": rn["busy"], "labels": [l["name"] for l in rn.get("labels", [])],
                                        "job": None})
            for r in runs:
                all_runs.append((repo, r, issues))
        all_runs.sort(key=lambda x: x[1]["created_at"], reverse=True)
        active = [x for x in all_runs if x[1]["status"] != "completed"]
        recent = all_runs[:20]
        # the latest finished Claude sessions, kept even when releases/screenshots push them out of the top 20
        snap["claude_runs"] = [{"id": r["id"], "repo": repo, "title": r.get("display_title"), "workflow": r["name"],
                                "conclusion": r["conclusion"], "created_at": r["created_at"]}
                               for repo, r, _ in all_runs
                               if "claude" in r["name"].lower() and r["status"] == "completed" and r["conclusion"] in ("success", "failure")][:10]
        chosen = {x[1]["id"]: x for x in active + recent}
        job_futs = {rid: pool.submit(run_jobs, x[0], x[1], token) for rid, x in chosen.items()}

        for rid, (repo, r, issues) in sorted(chosen.items(), key=lambda kv: kv[1][1]["created_at"], reverse=True):
            try:
                jobs = job_futs[rid].result()
            except Exception:  # noqa: BLE001
                jobs = []
            link = None
            if r.get("pull_requests"):
                pr = r["pull_requests"][0]
                link = {"kind": "PR", "number": pr["number"],
                        "url": f"https://github.com/{full(repo)}/pull/{pr['number']}"}
            elif r.get("display_title") in issues:
                link = issues[r["display_title"]]
            started = parse_time(r.get("run_started_at"))
            ended = parse_time(r["updated_at"]) if r["status"] == "completed" else datetime.now(timezone.utc)
            runners_used = sorted({j["runner"] for j in jobs if j["runner"]})
            snap["runs"].append({
                "id": r["id"], "repo": repo, "workflow": r["name"], "title": r.get("display_title"), "event": r["event"], "branch": r.get("head_branch"),
                "status": r["status"], "conclusion": r["conclusion"], "url": r["html_url"],
                "link": link, "runners": runners_used, "created_at": r["created_at"],
                "started_at": r.get("run_started_at"),
                "duration_s": int((ended - started).total_seconds()) if started and ended else None,
                "jobs": jobs,
            })
            for j in jobs:
                if j["status"] == "in_progress" and j["runner"]:
                    for rn in snap["runners"]:
                        if rn["name"] == j["runner"]:
                            st = parse_time(j["started_at"])
                            rn["job"] = {"repo": repo, "run_id": r["id"], "workflow": r["name"], "title": r.get("display_title"),
                                         "url": j["url"] or r["html_url"], "link": link,
                                         "started_at": j["started_at"],
                                         "running_s": int((datetime.now(timezone.utc) - st).total_seconds()) if st else None}

        snap["items"] = []
        extra = {r: sorted({x["link"]["number"] for x in snap["runs"]
                            if x["repo"] == r and x.get("link") and x["link"].get("kind") == "Issue"})
                 for r in REPOS}
        item_futs = [pool.submit(repo_items, r, token, extra[r]) for r in REPOS]
        for f in item_futs:
            try:
                snap["items"].extend(f.result())
            except Exception as e:  # noqa: BLE001
                errors.append(str(e))
        snap["items"].sort(key=lambda x: x["updated_at"], reverse=True)
        snap["releases"] = []
        for f in [pool.submit(release_summary, r, token) for r in release_repos()]:
            try:
                rs = f.result()
                if rs:
                    snap["releases"].append(rs)
            except Exception:  # noqa: BLE001
                pass

    svc = svc_f.result()
    for rn in snap["runners"]:
        rn["service"] = "Running" if svc.get(rn["name"]) == "active" else "Stopped"
    snap["pc"] = pc_f.result()
    snap["github_status"] = status_f.result()
    snap["took_ms"] = int((time.time() - t0) * 1000)
    return snap


# ---------------------------------------------------------------- review: PRs, issues, details, actions
_tok = {"at": 0, "v": None}


def token_cached():
    if time.time() - _tok["at"] > 300 or not _tok["v"]:
        _tok.update(at=time.time(), v=gh_token())
    return _tok["v"]


GATE_CONTEXTS = ("ci-ok", "ai-review", "screenshots")   # see gate.py

# The merge gate on GitHub's machines (.github/workflows/merge-gate.yml in each app) posts ci-ok and ai-review as
# github-actions[bot]. Any workflow in the repo can post a status with that name, so a pass from the bot counts only
# when GitHub confirms it: the status links to a run of merge-gate.yml from main's history, for this very commit,
# whose job for that context passed. Statuses from Mani's account (the PC, the dashboard) count as they are.
GATE_WF = ".github/workflows/merge-gate.yml"
GATE_JOBS = {"ci-ok": "build", "ai-review": "review"}
GATE_BOT = "github-actions[bot]"
_trust = {}        # status id -> True (a confirmed pass never changes)
_on_main_ = {}     # (repo, sha) -> True


def on_main_history(repo, sha, token):
    """True when commit sha is main or behind it, so a workflow run from it used a file that was on main."""
    if (repo, sha) in _on_main_:
        return True
    try:
        st = gh_get(f"repos/{full(repo)}/compare/{sha}...main", token).get("status")
    except Exception:  # noqa: BLE001
        return False
    if st in ("identical", "ahead"):
        _on_main_[(repo, sha)] = True
        return True
    return False


def gate_file_from_main(repo, run, token):
    """Whether a merge-gate run used the workflow file from main.
    workflow_dispatch runs the file at the ref it was started on: that must be main (a commit in main's history).
    pull_request_target runs the file from the PR's base branch, and GitHub records the PR's own commit as the
    run's commit, so the base is what counts: it must be main, at a commit in main's history, and the PR's base
    must never have been switched (a PR opened against a branch with its own gate file, then moved to main)."""
    ev = run.get("event")
    if ev == "workflow_dispatch":
        return run.get("head_branch") == "main" and on_main_history(repo, run.get("head_sha") or "", token)
    if ev != "pull_request_target":
        return False
    prs = [p for p in run.get("pull_requests") or [] if (p.get("base") or {}).get("ref") == "main"]
    if len(prs) != 1 or not on_main_history(repo, prs[0]["base"].get("sha") or "", token):
        return False
    events = gh_get(f"repos/{full(repo)}/issues/{prs[0]['number']}/events?per_page=100", token)
    return not any(e.get("event") == "base_ref_changed" for e in events)


def gate_status_ok(repo, x, sha, token):
    """Whether a gate commit status may be believed (see GATE_WF). Only a pass needs proof: a failure or a
    pending can only hold a merge back."""
    who = ((x.get("creator") or {}).get("login") or "").lower()
    if who == OWNER.lower():
        return True
    if who != GATE_BOT or x.get("context") not in GATE_JOBS:
        return False
    if x.get("state") != "success":
        return True
    if x.get("id") is not None and _trust.get(x["id"]):
        return True
    m = re.match(rf"https://github\.com/{re.escape(full(repo))}/actions/runs/(\d+)(?:$|[/?#])", x.get("target_url") or "")
    if not m:
        return False
    try:
        run = gh_get(f"repos/{full(repo)}/actions/runs/{m.group(1)}", token)
        if run.get("path") != GATE_WF or sha not in (run.get("display_title") or "") or not gate_file_from_main(repo, run, token):
            return False
        jobs = gh_get(f"repos/{full(repo)}/actions/runs/{m.group(1)}/jobs?filter=latest&per_page=20", token).get("jobs", [])
    except Exception:  # noqa: BLE001
        return False
    ok = any(j.get("name") == GATE_JOBS[x["context"]] and j.get("conclusion") == "success" for j in jobs)
    if ok and x.get("id") is not None:
        _trust[x["id"]] = True
    return ok


def gate_statuses(repo, sha, token):
    """The newest believable status per gate context on a commit: {context: status dict}."""
    st = gh_get(f"repos/{full(repo)}/commits/{sha}/statuses?per_page=100", token)
    seen = {}
    for x in st if isinstance(st, list) else st.get("statuses", []):   # newest first
        if x.get("context") in GATE_CONTEXTS and x["context"] not in seen and gate_status_ok(repo, x, sha, token):
            seen[x["context"]] = x
    return seen


def checks_summary(repo, sha, token):
    runs = gh_get(f"repos/{full(repo)}/commits/{sha}/check-runs?per_page=50", token).get("check_runs", [])
    items = [{"name": c["name"], "status": c["status"], "conclusion": c["conclusion"], "url": c["html_url"]}
             for c in runs]
    # merge gate results (commit statuses from the gate on GitHub or Mani's PC); all must be green to merge
    seen = gate_statuses(repo, sha, token)
    for ctx in GATE_CONTEXTS:
        x = seen.get(ctx)
        if not x:
            items.append({"name": ctx, "status": "queued", "conclusion": None, "url": None,
                          "description": "Not checked yet"})
        else:
            done = x["state"] != "pending"
            items.append({"name": ctx, "status": "completed" if done else "in_progress",
                          "conclusion": {"success": "success", "failure": "failure", "error": "failure"}.get(x["state"]),
                          "url": x.get("target_url"), "description": x.get("description")})
    if not items:
        state_ = "none"
    elif any(c["conclusion"] in ("failure", "timed_out", "cancelled", "action_required") for c in items):
        state_ = "failing"
    elif any(c["status"] != "completed" for c in items):
        state_ = "running"
    else:
        state_ = "passing"
    return state_, items


def pr_summary(repo, n, token):
    pr = gh_get(f"repos/{full(repo)}/pulls/{n}", token)
    cstate, checks = checks_summary(repo, pr["head"]["sha"], token)
    # merge gate failed or errored on this commit: the dashboard offers Re-check
    pr["_gate_bad"] = any(c["name"] in GATE_CONTEXTS and c.get("conclusion") == "failure" for c in checks)
    comments = gh_get(f"repos/{full(repo)}/issues/{n}/comments?per_page=100", token)
    # screenshots: the gate's screenshots check passed (real images, shown in the PR), or a screenshots comment
    shots = any(c["name"] == "screenshots" and c.get("conclusion") == "success" for c in checks) or \
        any("pr-screenshots" in (c.get("body") or "") for c in comments)
    return pr, cstate, shots, len(comments)


def merge_block_reason(pr, cstate):
    if pr.get("merged"):
        return "Already merged."
    if pr["state"] != "open":
        return "This PR is closed."
    if pr.get("draft"):
        return "This PR is a draft."
    if cstate == "failing":
        return "Checks are failing (merge gate: screenshots, build, tests or Claude review)."
    if cstate == "running":
        return "Checks are still running (or the PC has not checked this commit yet)."
    if cstate != "passing":
        return "No passing merge-gate checks on this commit."
    if pr.get("mergeable") is False or pr.get("mergeable_state") == "dirty":
        return "It has merge conflicts with the base branch."
    if pr.get("mergeable") is None:
        return "GitHub is still working out if it can be merged. Try again in a few seconds."
    if pr.get("mergeable_state") == "blocked":
        return "Branch protection rules block merging (required reviews or checks)."
    return None


def issue_row(repo, it, token):
    is_pr = "pull_request" in it
    row = {"kind": "pr" if is_pr else "issue", "repo": repo, "number": it["number"], "title": it["title"],
           "author": it["user"]["login"], "created_at": it["created_at"], "updated_at": it["updated_at"],
           "url": it["html_url"], "labels": [l["name"] for l in it.get("labels", [])],
           "comments": it.get("comments", 0)}
    if is_pr:
        try:
            pr, cstate, shots, _ = pr_summary(repo, it["number"], token)
            row.update(checks=cstate, screenshots=shots, draft=pr.get("draft"),
                       mergeable=pr.get("mergeable"), mergeable_state=pr.get("mergeable_state"),
                       branch=pr["head"]["ref"], block=merge_block_reason(pr, cstate))
        except Exception as e:  # noqa: BLE001
            row.update(checks="?", error=str(e))
    return row


pr_pool = ThreadPoolExecutor(max_workers=12)
_pr_cache = {}  # (repo, n) -> (key, fetched_at, summary)


def pr_row(repo, p, token):
    """Row for an open PR. The slow part (mergeable, checks, screenshots) is cached until the PR changes;
    it is re-checked every 20 s only while checks run or GitHub is still computing mergeability."""
    key = (p["updated_at"], p["head"]["sha"])
    cached = _pr_cache.get((repo, p["number"]))
    fresh = cached and cached[0] == key and (
        time.time() - cached[1] < 20 or (cached[2]["checks"] not in ("running",) and cached[2]["mergeable"] is not None))
    if fresh:
        summ = cached[2]
    else:
        try:
            pr, cstate, shots, _ = pr_summary(repo, p["number"], token)
            summ = {"checks": cstate, "screenshots": shots, "mergeable": pr.get("mergeable"), "gate_bad": pr.get("_gate_bad"),
                    "mergeable_state": pr.get("mergeable_state"), "block": merge_block_reason(pr, cstate)}
        except Exception as e:  # noqa: BLE001
            summ = {"checks": "?", "screenshots": None, "mergeable": None, "mergeable_state": None, "block": str(e)}
        _pr_cache[(repo, p["number"])] = (key, time.time(), summ)
    row = {"kind": "pr", "repo": repo, "number": p["number"], "title": p["title"], "author": p["user"]["login"],
           "created_at": p["created_at"], "updated_at": p["updated_at"], "url": p["html_url"],
           "labels": [l["name"] for l in p.get("labels", [])], "draft": p.get("draft"), "branch": p["head"]["ref"], "base": p["base"]["ref"]}
    row.update(summ)
    row["merge_queue"] = merge_queue_view(repo, p["number"])
    return row


def repo_items(repo, token, extra_numbers=()):
    """Open PRs (from the pulls list) + open issues (issues list, plus issues seen in recent runs,
    because GitHub's issue list can lag behind)."""
    seen, out = set(), []
    pulls = gh_get(f"repos/{full(repo)}/pulls?state=open&per_page=50", token)
    for row in pr_pool.map(lambda p: pr_row(repo, p, token), pulls):
        out.append(row); seen.add(row["number"])
    for it in gh_get(f"repos/{full(repo)}/issues?state=open&per_page=50", token):
        if it["number"] not in seen and "pull_request" not in it:
            out.append(issue_row(repo, it, token)); seen.add(it["number"])
    for n in extra_numbers:
        if n in seen:
            continue
        try:
            it = gh_get(f"repos/{full(repo)}/issues/{n}", token)
        except Exception:  # noqa: BLE001
            continue
        if it["state"] == "open":
            out.append(issue_row(repo, it, token)); seen.add(n)
    return out


def _old_repo_items(repo, token):
    out = []
    for it in gh_get(f"repos/{full(repo)}/issues?state=open&per_page=50", token):
        is_pr = "pull_request" in it
        row = {"kind": "pr" if is_pr else "issue", "repo": repo, "number": it["number"], "title": it["title"],
               "author": it["user"]["login"], "created_at": it["created_at"], "updated_at": it["updated_at"],
               "url": it["html_url"], "labels": [l["name"] for l in it.get("labels", [])],
               "comments": it.get("comments", 0)}
        if is_pr:
            try:
                pr, cstate, shots, _ = pr_summary(repo, it["number"], token)
                row.update(checks=cstate, screenshots=shots, draft=pr.get("draft"),
                           mergeable=pr.get("mergeable"), mergeable_state=pr.get("mergeable_state"),
                           branch=pr["head"]["ref"], block=merge_block_reason(pr, cstate))
            except Exception as e:  # noqa: BLE001
                row.update(checks="?", error=str(e))
        out.append(row)
    return out


def rewrite_html(html, repo):
    """Send private repo images through our local proxy (the browser can't log in to GitHub)."""
    import re
    if not html:
        return html

    def img(m):
        r, rest = m.group(1), m.group(2)
        if r not in REPOS:
            return m.group(0)
        from urllib.parse import quote
        return f'src="/api/img?repo={quote(r)}&p={quote(rest)}"'
    return re.sub(r'src="https://github\.com/' + OWNER + r'/([^/"]+)/(?:blob|raw)/([^"?]+)(?:\?raw=true)?"', img, html)


def detail(kind, repo, ident):
    token = token_cached()
    if not token:
        return {"error": f"gh is not logged in as {OWNER}"}
    if repo not in REPOS and not (kind == "run" and repo in release_repos()):   # release logs of the phone app too
        return {"error": "unknown repo"}
    full_json = "application/vnd.github.full+json"
    if kind in ("pr", "issue"):
        n = int(ident)
        issue = gh_get(f"repos/{full(repo)}/issues/{n}", token, full_json)
        comments = gh_get(f"repos/{full(repo)}/issues/{n}/comments?per_page=100", token, full_json)
        d = {"kind": "pr" if "pull_request" in issue else "issue", "repo": repo, "number": n,
             "title": issue["title"], "state": issue["state"], "author": issue["user"]["login"],
             "created_at": issue["created_at"], "url": issue["html_url"],
             "labels": [l["name"] for l in issue.get("labels", [])],
             "body_html": rewrite_html(issue.get("body_html"), repo),
             "comments": [{"author": c["user"]["login"], "created_at": c["created_at"], "url": c["html_url"],
                           "body_html": rewrite_html(c.get("body_html"), repo)} for c in comments]}
        plan = latest_plan(comments)
        if plan:
            d["plan"] = {"author": plan["user"]["login"], "created_at": plan["created_at"], "url": plan["html_url"],
                         "body": plan.get("body") or "", "body_html": rewrite_html(plan.get("body_html"), repo),
                         "version": sum(1 for c in comments if (c.get("body") or "").lstrip().startswith("## Task plan"))}
        if d["kind"] == "pr":
            pr = gh_get(f"repos/{full(repo)}/pulls/{n}", token)
            cstate, checks = checks_summary(repo, pr["head"]["sha"], token)
            files = gh_get(f"repos/{full(repo)}/pulls/{n}/files?per_page=100", token)
            d.update(merged=pr.get("merged"), draft=pr.get("draft"), mergeable=pr.get("mergeable"),
                     mergeable_state=pr.get("mergeable_state"), branch=pr["head"]["ref"],
                     base=pr["base"]["ref"], additions=pr.get("additions"), deletions=pr.get("deletions"),
                     changed_files=pr.get("changed_files"), checks_state=cstate, checks=checks,
                     block=merge_block_reason(pr, cstate),
                     files=[{"name": f["filename"], "status": f["status"], "additions": f["additions"],
                             "deletions": f["deletions"], "patch": f.get("patch"),
                             "binary": f.get("patch") is None} for f in files],
                     lapi_rule=(repo == "Lapi"))
        return d
    if kind == "run":
        rid = int(ident)
        r = gh_get(f"repos/{full(repo)}/actions/runs/{rid}", token)
        jobs = gh_get(f"repos/{full(repo)}/actions/runs/{rid}/jobs?per_page=20", token).get("jobs", [])
        d = {"kind": "run", "repo": repo, "id": rid, "title": r.get("display_title"), "workflow": r["name"],
             "event": r["event"], "status": r["status"], "conclusion": r["conclusion"], "url": r["html_url"],
             "created_at": r["created_at"], "started_at": r.get("run_started_at"), "updated_at": r["updated_at"],
             "jobs": [{"id": j["id"], "name": j["name"], "status": j["status"], "conclusion": j["conclusion"],
                       "runner": j.get("runner_name"), "started_at": j.get("started_at"),
                       "completed_at": j.get("completed_at"), "url": j["html_url"],
                       "steps": [{"name": s["name"], "status": s["status"], "conclusion": s["conclusion"],
                                  "started_at": s.get("started_at"), "completed_at": s.get("completed_at")}
                                 for s in j.get("steps", [])]} for j in jobs]}
        # log: live from the PC runner while running, else GitHub's stored log for the first job
        live = next((j for j in d["jobs"] if j["status"] == "in_progress" and j["runner"]), None)
        if live and live["runner"].startswith("mani-pc-"):
            lg = runner_log(live["runner"])
            d["log"] = {"source": "live", "runner": live["runner"], "lines": lg.get("lines", [])}
        else:
            done = next((j for j in d["jobs"] if j["status"] == "completed"), None)
            lines = []
            if done:
                key = ("joblog", done["id"])
                if key not in job_cache:
                    try:
                        job_cache[key] = gh_job_log(repo, done["id"], token).splitlines()[-600:]
                    except Exception:  # noqa: BLE001
                        job_cache[key] = []
                lines = job_cache[key]
            d["log"] = {"source": "stored" if lines else "none", "lines": lines}
        return d
    return {"error": "unknown kind"}


def proxy_image(repo, path_):
    """Fetch a file from a private repo (raw) for an <img>. Only the 4 known repos, only images."""
    if repo not in REPOS or ".." in path_ or not path_.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
        return None, None
    token = token_cached()
    from urllib.parse import quote
    req = urllib.request.Request(f"https://raw.githubusercontent.com/{full(repo)}/{quote(path_)}",
                                 headers={"Authorization": "Bearer " + token, "User-Agent": "local-runners-dashboard"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            ctype = "image/png" if path_.lower().endswith(".png") else r.headers.get("Content-Type", "image/jpeg")
            return r.read(), ctype
    except Exception:  # noqa: BLE001
        return None, None


# ---------------------------------------------------------------- merge when the checks pass
# Mani's Merge tap is kept until the PR can merge: brought up to date with main, checked again by the merge
# gate, then merged at exactly the commit the gate passed. One PR per app at a time, oldest tap first: each
# merge moves main, so the next PR is brought up to date after it. A change to the PR that isn't this update
# (a new push, a robot rebase) stops it, so nothing merges that Mani didn't press Merge on.
MERGE_FILE = os.path.join(HERE, "merge_queue.json")
_mq_lock = threading.RLock()
MQ_GIVE_UP = 24 * 3600     # stop waiting after a day
MQ_KEEP_DONE = 3600        # show how it ended for an hour
MQ_UPDATE_WAIT = 180       # GitHub makes the update commit a little after it answers


def _mq_load():
    q = load_json(MERGE_FILE, {})
    return q if isinstance(q, dict) else {}


def _mq_save(q):
    save_json(MERGE_FILE, q)


def merge_queue_view(repo, n):
    """What the dashboard is doing with a Merge tap on this PR, for the PR's row; None when nothing."""
    with _mq_lock:
        e = _mq_load().get(f"{repo}#{n}")
    if not e:
        return None
    return {"state": e.get("state"), "note": e.get("note"), "at": e.get("at"), "done": bool(e.get("done_at"))}


def _mq_step(e, token):
    """Move one waiting merge on by one step. Returns (state, message) when it has ended, else None."""
    repo, n = e["repo"], e["number"]
    pr = gh_get(f"repos/{full(repo)}/pulls/{n}", token)
    if pr.get("merged"):
        return "merged", "Merged."
    if pr["state"] != "open":
        return "stopped", "Not merged: the PR was closed."
    head = pr["head"]["sha"]
    if head != e["sha"]:
        # the only change allowed is GitHub's own update with main: a commit whose parents are the commit
        # Mani pressed Merge on and a commit on main
        parents = [x["sha"] for x in gh_get(f"repos/{full(repo)}/commits/{head}", token).get("parents", [])]
        if e.get("updating") and len(parents) == 2 and parents[0] == e["sha"] and on_main_history(repo, parents[1], token):
            e.update(sha=head, updating=False)
        else:
            return "stopped", "Not merged: the PR got new changes after you pressed Merge. Look at them, then press Merge again."
    if pr.get("draft"):
        return "stopped", "Not merged: it's a draft."
    if pr.get("mergeable") is False or pr.get("mergeable_state") == "dirty":
        return "stopped", "Not merged: it conflicts with main. Ask Claude to fix the conflicts, then press Merge again."
    behind = gh_get(f"repos/{full(repo)}/compare/{pr['base']['ref']}...{head}", token).get("behind_by", 0)
    if behind > 0:
        if e.get("updating") and time.time() - e.get("updated_at", 0) < MQ_UPDATE_WAIT:
            return None
        code, res = gh_send("PUT", f"repos/{full(repo)}/pulls/{n}/update-branch", token, {"expected_head_sha": head})
        if code != 202:
            return "stopped", "Not merged: it couldn't be brought up to date with main: " + str(res.get("message"))
        e.update(updating=True, updated_at=time.time(), state="updating",
                 note="Bringing it up to date with main. Then the merge gate checks it again, and it merges by itself.")
        return None
    cstate, _ = checks_summary(repo, head, token)
    if cstate == "failing":
        return "stopped", ("Not merged: the merge gate found problems on the current commit "
                           "(screenshots, build, tests or Claude review). Open it to see what failed.")
    if cstate != "passing" or pr.get("mergeable") is None:
        e.update(state="checking", note="The merge gate is checking it (screenshots, build, tests and Claude review). "
                                        "It merges by itself when they pass.")
        return None
    if pr.get("mergeable_state") == "blocked":
        return "stopped", "Not merged: branch protection rules block it (required reviews or checks)."
    code, res = gh_send("PUT", f"repos/{full(repo)}/pulls/{n}/merge", token, {"merge_method": "squash", "sha": head})
    if code != 200:
        e["tries"] = e.get("tries", 0) + 1
        if e["tries"] >= 5:
            return "stopped", "Not merged: GitHub refused the merge: " + str(res.get("message"))
        return None
    msg = "Merged (squash)."
    if pr["head"].get("repo") and pr["head"]["repo"].get("full_name") == full(repo):
        from urllib.parse import quote
        dc, dres = gh_send("DELETE", f"repos/{full(repo)}/git/refs/heads/{quote(pr['head']['ref'])}", token)
        msg += " Branch deleted." if dc == 204 else f" Branch not deleted: {dres.get('message')}"
    return "merged", msg


def merge_queue_run(only_repo=None):
    """One pass over the waiting merges: per app, move the oldest on; the others wait their turn."""
    token = token_cached()
    with _mq_lock:
        q, now = _mq_load(), time.time()
        for k, e in list(q.items()):
            if e.get("done_at") and now - e["done_at"] > MQ_KEEP_DONE:
                del q[k]
        by_repo = {}
        for e in sorted(q.values(), key=lambda x: x.get("at", 0)):
            if not e.get("done_at") and (not only_repo or e["repo"] == only_repo):
                by_repo.setdefault(e["repo"], []).append(e)
        for es in by_repo.values():
            while es:
                e = es[0]
                try:
                    end = _mq_step(e, token)
                except Exception:  # noqa: BLE001
                    end = None
                    e["note"] = "Couldn't reach GitHub just now. Trying again in a moment."
                if not end and now - e.get("at", now) > MQ_GIVE_UP:
                    end = ("stopped", "Not merged: still not ready after a day. Press Merge again to keep waiting.")
                if not end:
                    for w in es[1:]:
                        w.update(state="waiting", note=f"Waits for PR #{e['number']} to merge first, because each merge changes main.")
                    break
                e.update(state=end[0], note=end[1], done_at=time.time())
                _pr_cache.pop((e["repo"], e["number"]), None)
                es.pop(0)
        _mq_save(q)


def merge_queue_loop():
    while True:
        try:
            if _mq_load():
                merge_queue_run()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(30)


def merge_request(repo, n, token):
    """Mani pressed Merge: merge now if it can, or keep the tap and merge when the checks pass."""
    pr = gh_get(f"repos/{full(repo)}/pulls/{n}", token)
    cstate, _ = checks_summary(repo, pr["head"]["sha"], token)
    reason = merge_block_reason(pr, cstate)
    # these don't fix themselves by waiting
    if reason and (pr.get("merged") or pr["state"] != "open" or pr.get("draft") or cstate == "failing"
                   or pr.get("mergeable") is False or pr.get("mergeable_state") in ("dirty", "blocked")):
        return 409, {"message": "Not merged: " + reason}
    k = f"{repo}#{n}"
    with _mq_lock:
        q = _mq_load()
        if k in q and not q[k].get("done_at"):
            return 202, {"message": "Already waiting to merge. " + (q[k].get("note") or ""), "queued": True}
        q[k] = {"repo": repo, "number": n, "sha": pr["head"]["sha"], "at": time.time(), "state": "checking",
                "note": "Waiting to merge."}
        _mq_save(q)
        merge_queue_run(only_repo=repo)
        e = _mq_load().get(k) or {}
    if e.get("state") == "merged":
        return 200, {"message": e.get("note") or "Merged."}
    if e.get("state") == "stopped":
        return 409, {"message": e.get("note")}
    return 202, {"message": "It merges by itself when the checks pass. " + (e.get("note") or ""), "queued": True}


def act(body):
    """Merge / close / comment. Only from the dashboard page, only after Mani confirmed in the page."""
    token = token_cached()
    repo, n, action = body.get("repo"), body.get("number"), body.get("action")
    if action in ("publish", "promote"):
        return dispatch_release(body, token)
    if action == "deploy":
        return dispatch_deploy(body, token)
    if action == "build_on":
        return set_build_on(body, token)
    if action == "cancel_build":
        return cancel_build(body, token)
    if action == "runner":
        return runner_service(body.get("name"), body.get("op"))
    if action == "update_now":
        import autoupdate
        if os.name != "nt":
            return 409, {"ok": False, "message": "Only the PC updates itself."}
        return 200, {"ok": True, "message": autoupdate.update_now()}
    if action == "create_issue":
        title = (body.get("title") or "").strip()
        kind = body.get("kind") if body.get("kind") in ("Fix", "New feature", "Change") else "Change"
        text = (body.get("text") or "").strip()
        model = body.get("model") if body.get("model") in MODEL_LABELS else settings()["default_model"]
        skip_plan = bool(body.get("skip_plan"))
        if repo not in REPOS or len(title) < 4:
            return 400, {"message": "Pick an app and write a title of at least 4 characters."}
        labels = [MODEL_LABELS[model][0]] + (["approved"] if skip_plan else [])
        for lb in labels:
            ensure_label(repo, lb, token)
        issue_body = (f"**Type:** {kind}\n**Model:** {model}\n**Planning:** {'skipped (tiny fix)' if skip_plan else 'plan first, then build'}"
                      + f"\n\n{text}\n\n_Created from the Workshop dashboard._")
        code, res = gh_send("POST", f"repos/{full(repo)}/issues", token, {"title": title[:200], "body": issue_body, "labels": labels})
        if code != 201:
            return code, {"message": "Could not create the task: " + str(res.get("message"))}
        watch_new_issue(repo, res["number"], res["title"], res["created_at"])
        return 201, {"message": f"Task created: {repo} #{res['number']}", "url": res["html_url"], "number": res["number"]}
    if repo not in REPOS or not isinstance(n, int):
        return 400, {"message": "bad request"}
    if action == "comment":
        text = (body.get("text") or "").strip()
        if not text:
            return 400, {"message": "Comment is empty."}
        code, res = gh_send("POST", f"repos/{full(repo)}/issues/{n}/comments", token, {"body": text})
        return code, {"message": "Comment posted." if code == 201 else res.get("message"), "url": res.get("html_url")}
    if action in ("approve", "request_changes", "edit_plan"):
        from urllib.parse import quote
        text = (body.get("text") or "").strip()
        if action == "request_changes":
            if not text:
                return 400, {"message": "Write what should change."}
            code, res = gh_send("POST", f"repos/{full(repo)}/issues/{n}/comments", token, {"body": text})
            return code, {"message": "Sent. Claude will post a revised plan." if code == 201 else res.get("message")}
        if action == "edit_plan":
            if len(text) < 10:
                return 400, {"message": "The plan is empty."}
            code, res = gh_send("POST", f"repos/{full(repo)}/issues/{n}/comments", token,
                                {"body": "## Task plan (edited by Mani)\n\n" + text})
            if code != 201:
                return code, {"message": "Could not post the plan: " + str(res.get("message"))}
        ensure_label(repo, "approved", token)
        code, res = gh_send("POST", f"repos/{full(repo)}/issues/{n}/labels", token, {"labels": ["approved"]})
        gh_send("DELETE", f"repos/{full(repo)}/issues/{n}/labels/{quote('needs-approval')}", token)
        return code, {"message": ("Edited plan posted and approved. Claude starts building." if action == "edit_plan"
                                  else "Approved. Claude starts building.") if code == 200 else res.get("message")}
    if action == "start_claude":
        issue = gh_get(f"repos/{full(repo)}/issues/{n}", token)
        model = body.get("model")
        if model in MODEL_LABELS:
            # swap the model label: remove any other model:* label, add the picked one
            from urllib.parse import quote
            for l in issue.get("labels", []):
                if l["name"].startswith("model:") and l["name"] != MODEL_LABELS[model][0]:
                    gh_send("DELETE", f"repos/{full(repo)}/issues/{n}/labels/{quote(l['name'])}", token)
            ensure_label(repo, MODEL_LABELS[model][0], token)
            gh_send("POST", f"repos/{full(repo)}/issues/{n}/labels", token, {"labels": [MODEL_LABELS[model][0]]})
        if any(l["name"] == "claude" for l in issue.get("labels", [])):
            # adding a label that is already there fires no event: take it off first
            gh_send("DELETE", f"repos/{full(repo)}/issues/{n}/labels/claude", token)
        code, res = gh_send("POST", f"repos/{full(repo)}/issues/{n}/labels", token, {"labels": ["claude"]})
        return code, {"message": "Asked Claude to start (added the claude label)." if code == 200 else res.get("message")}
    if action == "close":
        patch = {"state": "closed"}
        if body.get("reason") == "not_planned":   # a rejected plan or a task Mani doesn't want
            patch["state_reason"] = "not_planned"
        code, res = gh_send("PATCH", f"repos/{full(repo)}/issues/{n}", token, patch)
        if code == 200 and any(l["name"] == "needs-approval" for l in res.get("labels", [])):
            # a closed issue isn't waiting for approval any more
            gh_send("DELETE", f"repos/{full(repo)}/issues/{n}/labels/needs-approval", token)
        return code, {"message": ("Closed as not planned." if patch.get("state_reason") else "Closed.") if code == 200 else res.get("message")}
    if action == "recheck":   # run the merge gate again on the PR's current commit
        import gate
        pr = gh_get(f"repos/{full(repo)}/pulls/{n}", token)
        gate.recheck(repo, pr["head"]["sha"], token, pr["number"])
        where = "GitHub's machines" if gate.github_gate(repo, token) else "The PC"
        return 200, {"message": f"{where} will check this PR again (screenshots, build, tests and Claude review)."}
    if action == "merge":
        return merge_request(repo, n, token)
    if action == "merge_cancel":
        with _mq_lock:
            q = _mq_load()
            e = q.pop(f"{repo}#{n}", None)
            _mq_save(q)
        waiting = e and not e.get("done_at")
        return 200, {"message": "Stopped. It won't merge by itself; press Merge again when you want it." if waiting
                     else "Nothing was waiting to merge."}
    return 400, {"message": "unknown action"}


# ---------------------------------------------------------------- orchestration (live task stages)
STAGES = ["Received", "Queued", "On runner", "Working", "Publishing", "Done"]


def claude_activity(lines):
    """What Claude is doing right now, guessed from the newest lines of the live log."""
    import re
    for line in reversed(lines[-150:]):
        m = re.search(r'"name":\s*"([A-Za-z_]+)"', line)
        low = line.lower()
        if m:
            tool = m.group(1)
            if tool in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
                return "editing code"
            if tool in ("Read", "Grep", "Glob", "LS"):
                return "reading code"
            if tool == "TodoWrite":
                return "planning"
            if "comment" in tool.lower():
                return "updating its GitHub comment"
        if '"command"' in low:
            if re.search(r"screenshot|playwright|chrom", low):
                return "taking screenshots"
            if re.search(r"npm (run )?(build|test)|pytest|vitest|jest|flutter test", low):
                return "building / testing"
            if "gh pr create" in low:
                return "opening a pull request"
            if re.search(r"git (commit|push)", low):
                return "committing changes"
            return "running commands"
        if '"type": "text"' in low or '"type":"text"' in low:
            return "thinking / writing"
    return "thinking"


CLAUDE_TRACK = ["Planning", "Waiting for you", "Building", "Testing", "Screenshots", "PR ready"]
_TEST_RE = (r"\b(test|tests|gradle|gradlew|pytest|vitest|jest|flutter (test|analyze)|dart (analyze|test)|tsc|eslint|lint"
            r"|cargo (test|build|check)|go test|npm (run )?(test|build|lint)|npx (vitest|jest|tsc|playwright test)"
            r"|python3? -m (pytest|unittest))\b")
STALE_S = 60
_TS = None


def _line_ts(line):
    """Runner log lines start with the runner's own timestamp: 2026-12-03T09:24:28.4904372Z ..."""
    import re
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z", line)
    return (m.group(1) + "Z") if m else None


def claude_events(lines):
    """Claude's real tool calls from the stream-json in the runner log, oldest first: [(ts, activity, detail)].
    Only structured JSON keys count ("name" of a tool_use, its "command"); text Claude writes never does.
    Also returns "stage=" / "phase=" lines that the workflow prints, as (ts, value)."""
    import re
    ev, marks, saw_test, pending_bash = [], [], False, None
    for line in (lines or [])[-3000:]:
        ts = _line_ts(line)
        body = line[29:] if ts else line
        sm = re.match(r"\s*(?:stage|phase)=([a-z-]+)\s*$", body)
        if sm:
            marks.append((ts, sm.group(1)))
            continue
        t = re.match(r'\s*"name":\s*"([A-Za-z_]+)",?\s*$', body)
        if t:
            tool = t.group(1)
            if tool in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
                ev.append((ts, "fixing" if saw_test else "editing", tool))
            elif tool in ("Read", "Grep", "Glob", "LS"):
                ev.append((ts, "reading", tool))
            elif tool == "Bash":
                pending_bash = ts
            elif tool == "TodoWrite":
                ev.append((ts, "todo", tool))
            continue
        c = re.match(r'\s*"command":\s*"(.*)', body)
        if c and pending_bash:
            cmd = c.group(1).lower()[:6000]
            if "gh pr create" in cmd:
                act = "pr"
            elif "gh issue comment" in cmd or "gh pr comment" in cmd:
                act = "commenting"
            elif re.search(r"\bplaywright\b|screenshot|\bshot\.js\b|/shots?\b", cmd) and "playwright test" not in cmd:
                act = "uicheck"
            elif re.search(_TEST_RE, cmd) and not re.search(r"\b(npm (ci|install)|pip install)\b", cmd):
                act, saw_test = "testing", True
            elif re.search(r"\.write\(|write_text\(|\bsed -i\b|\btee\b|\bpatch -p", cmd):
                act = "fixing" if saw_test else "editing"
            elif re.search(r"\bvite\b|npm (run )?(dev|start|preview)\b|http-server|python3? -m http\.server", cmd):
                act = "serve"
            elif re.match(r"gh (issue|pr) (view|list|diff)\b", cmd):
                act = "reading"
            elif re.search(r"\bgit (commit|push)\b", cmd):
                act = "committing"
            elif re.match(r"(cat|ls|find|grep|rg|head|tail|sed -n|wc|tree)\b", cmd):
                act = "reading"
            else:
                act = "command"
            ev.append((pending_bash, act, c.group(1)[:80].replace('\\"', '"')))
            pending_bash = None
    return ev, marks


SUB = {"reading": "Reading code", "editing": "Editing files", "fixing": "Fixing", "testing": "Running tests",
       "pr": "Opening PR", "screenshots": "Taking screenshots", "commenting": "Writing a comment",
       "committing": "Committing changes", "command": "Running a command", "todo": "Making a to-do list",
       "uicheck": "Checking the UI (own screenshots)", "serve": "Starting the app to check it"}


def claude_stage(run_, live_lines=None):
    """Stage of a Claude run on the track Planning > Waiting for you > Building > Testing > Screenshots > PR ready.
    Evidence only: the in-progress step from GitHub's jobs API, "stage=" lines and Claude's tool calls (with their
    runner timestamps). Returns a dict (tstage, label, sub, phase, ev_at, ev_src, claude_step) or None."""
    wf = run_["workflow"].lower()
    kind = "screenshots" if "screenshot" in wf else "review" if "mention" in wf else "issue" if "claude" in wf else None
    if not kind or run_["status"] == "completed":
        return None
    jobs = run_["jobs"] or []
    work = [j for j in jobs if j["name"] != "route" and j.get("conclusion") != "skipped"]
    job = next((j for j in work if j["status"] == "in_progress"), None)
    out = {"phase": None, "sub": None, "ev_at": None, "ev_src": None, "claude_step": False}
    if not job:
        routing = next((j for j in jobs if j["name"] == "route" and j["status"] == "in_progress"), None)
        if routing:
            st = next((s for s in routing.get("steps", []) if s["status"] == "in_progress"), None)
            return {**out, "tstage": 0, "label": "Starting", "sub": "Deciding: plan, build or nothing",
                    "ev_at": (st or routing).get("started_at"), "ev_src": f"GitHub: job route, step {(st or {}).get('name', 'starting')}"}
        return {**out, "tstage": 4 if kind == "screenshots" else 0, "label": "Queued", "sub": "Waiting for a free worker",
                "ev_at": run_.get("created_at"), "ev_src": "GitHub: run queued"}
    phase = "screenshots" if kind == "screenshots" else "review" if kind == "review" else \
        {"plan": "plan", "build": "build", "autofix": "build"}.get(job["name"], "build")
    out["phase"] = phase
    base = {"plan": (0, "Planning"), "build": (2, "Building"), "review": (2, "Reviewing"), "screenshots": (4, "Taking screenshots")}[phase]
    if not job.get("runner"):
        return {**out, "tstage": base[0], "label": "Queued", "sub": "Waiting for a free worker",
                "ev_at": job.get("created_at") or run_.get("created_at"), "ev_src": f"GitHub: job {job['name']} queued"}
    step = next((s for s in job.get("steps", []) if s["status"] == "in_progress"), None)
    if not step:
        return {**out, "tstage": base[0], "label": base[1], "sub": "Between steps",
                "ev_at": job.get("started_at"), "ev_src": f"GitHub: job {job['name']} on {job['runner']}"}
    sname, low = step["name"], step["name"].lower()
    src = f"GitHub step: {sname}"
    if kind == "screenshots" or "screenshot" in low:
        return {**out, "tstage": 4, "label": "Taking screenshots", "sub": f"Step: {sname}", "ev_at": step.get("started_at"), "ev_src": src}
    if "claude" not in low:
        if "approval" in low:
            return {**out, "tstage": 1, "label": "Waiting for you", "sub": "Plan posted, asking for your approval",
                    "ev_at": step.get("started_at"), "ev_src": src}
        return {**out, "tstage": base[0], "label": base[1], "sub": f"Step: {sname}", "ev_at": step.get("started_at"), "ev_src": src}
    # the Claude step itself: what Claude really did last, from its own tool calls after the step started
    out["claude_step"] = True
    ev, marks = claude_events(live_lines)
    started = step.get("started_at") or ""
    ev = [e for e in ev if e[0] and e[0] >= started[:19] + "Z"] if started else ev
    if marks and marks[-1][1] == "revise":
        phase = "plan"
    if not ev:
        return {**out, "tstage": base[0], "label": base[1], "sub": "Claude started, no tool call yet",
                "ev_at": started or None, "ev_src": src}
    ts, act, det = ev[-1]
    sub = SUB.get(act, "Working")
    esrc = f"Claude tool call: {det}"
    if phase == "plan":
        return {**out, "tstage": 0, "label": "Planning", "sub": "Writing plan" if act == "commenting" else "Reading code" if act == "reading" else sub,
                "ev_at": ts, "ev_src": esrc}
    if phase == "review":
        return {**out, "tstage": 3 if act == "testing" else 2, "label": "Reviewing", "sub": sub, "ev_at": ts, "ev_src": esrc}
    label, idx = {"testing": ("Testing", 3), "pr": ("Opening PR", 4), "screenshots": ("Taking screenshots", 4)}.get(act, ("Building", 2))
    return {**out, "tstage": idx, "label": label, "sub": sub, "ev_at": ts, "ev_src": esrc}


_trigger_cache = {}


def claude_trigger(repo, r, issue_n, token):
    """What really started this run, from GitHub's own records: the label event or the comment (with its id)."""
    key = r["id"]
    if key in _trigger_cache:
        return _trigger_cache[key]
    who = (r.get("triggering_actor") or r.get("actor") or {}).get("login", "")
    created = parse_time(r["created_at"])
    when_ = created.astimezone().strftime("%H:%M:%S")
    res = None
    try:
        if issue_n and r["event"] == "issues":
            evs = gh_get(f"repos/{full(repo)}/issues/{issue_n}/events?per_page=100", token)
            near = [e for e in evs if e.get("event") in ("labeled", "unlabeled", "reopened")
                    and -20 <= (created - parse_time(e["created_at"])).total_seconds() <= 3]
            lab = next((e for e in reversed(near) if e.get("event") == "labeled"), None)
            if lab:
                res = f"label “{lab['label']['name']}” added by {lab['actor']['login']} at {parse_time(lab['created_at']).astimezone().strftime('%H:%M:%S')}"
            else:
                res = f"issue opened by {who} at {when_}"
        elif issue_n and r["event"] == "issue_comment":
            from datetime import timedelta
            since = (created - timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
            cs = gh_get(f"repos/{full(repo)}/issues/{issue_n}/comments?since={since}&per_page=50", token)
            c = next((c for c in reversed(cs) if (created - parse_time(c["created_at"])).total_seconds() >= -3
                      and c["user"]["login"] == who), None)
            if c:
                txt = " ".join((c.get("body") or "").split())[:50]
                res = f"comment {c['id']} by {who} at {parse_time(c['created_at']).astimezone().strftime('%H:%M:%S')}: “{txt}”"
    except Exception:  # noqa: BLE001
        res = None
    if not res:
        what = {"issue_comment": "comment", "issues": "issue event", "pull_request": "PR update",
                "workflow_dispatch": "started by hand", "push": "push"}.get(r["event"], r["event"])
        res = f"{what} by {who} at {when_}" if who else f"{what} at {when_}"
    else:
        _trigger_cache[key] = res
    return res


def task_stage(run_, live_lines=None):
    """Map a workflow run to (stage index, label, detail, failed)."""
    st = run_["status"]
    if st != "completed" and st != "in_progress":
        return 1, "Queued", "waiting for a free runner on the PC", False
    job = next((j for j in run_["jobs"] if j["status"] == "in_progress"), None) or (run_["jobs"][0] if run_["jobs"] else None)
    is_claude = "claude" in run_["workflow"].lower()
    wf = run_["workflow"].lower()
    if st == "in_progress" and ("play store" in wf or "release" in wf or "promote" in wf) and job and job.get("runner"):
        step = next((s for s in job.get("steps", []) if s["status"] == "in_progress"), None)
        label = "Promoting release" if "promote" in wf else "Building release"
        return 3, label, f"{job['runner']}: {(step or {}).get('name', 'starting')}", False
    if st == "completed":
        if run_["conclusion"] == "success":
            return 5, "Done", "finished", False
        if run_["conclusion"] == "skipped":
            return 5, "Skipped", "nothing to do for this event", False
        failed_step = next((s["name"] for j in run_["jobs"] for s in j.get("steps", []) if s["conclusion"] == "failure"), "")
        return 5, "Failed", failed_step or (run_["conclusion"] or "failed"), True
    if not job or not job.get("runner"):
        return 1, "Queued", "waiting for a free runner on the PC", False
    step = next((s for s in job.get("steps", []) if s["status"] == "in_progress"), None)
    name = (step or {}).get("name", "")
    low = name.lower()
    if not step or any(k in low for k in ("set up job", "check out", "checkout", "setup-node", "note the start",
                                           "look up", "free the preview")):
        return 2, "On runner", f"{job['runner']}: {name or 'setting up'}", False
    if "claude" in low:
        return 3, "Claude working", claude_activity(live_lines or []), False
    if "screenshot" in low or "build and serve" in low:
        return 3, "Taking screenshots", name, False
    if low.startswith("post") or "commit" in low or "comment" in low or "upload" in low:
        return 4, "Publishing", name, False
    return 3, "Working", name, False


REL_STAGES = ["Setup", "Web build", "Signed AAB", "Bundle check", "Upload to Play", "Tester link", "Done"]


RELEASE_FILES = ("play-release.yml", "play-promote.yml", "live-deploy.yml")


def is_release_wf(name, path=""):
    """A Play release, promote or live deploy run. GitHub puts the run's own title in "name" when the workflow sets
    run-name (a test build is named "Test build (nothing uploaded)"), so the workflow file decides first."""
    if (path or "").rsplit("/", 1)[-1] in RELEASE_FILES:
        return True
    n = (name or "").lower()
    return "play store" in n or "play-release" in n or "play release" in n or "promote" in n or "live deploy" in n


def on_github(runner):
    """True when a job runs on one of GitHub's own machines (not a worker on the PC)."""
    return bool(runner) and runner.startswith(("GitHub Actions", "Hosted Agent"))


def is_test_build(r):
    """A run of the release workflow that only built and checked the bundle (dry_run): nothing reached Google Play."""
    return "test build" in (r.get("display_title") or "").lower()


def release_stage(jobs, status, conclusion):
    """Map the real job steps of a Play release onto REL_STAGES. Returns (index, step name, failed)."""
    def bucket(step):
        s = step.lower()
        if "web app" in s or "sync it into android" in s:
            return 1
        if "signed aab" in s or "bundletool" in s:
            return 2
        if "check the bundle" in s:
            return 3
        if "upload to google play" in s or "release notes" in s or "promote" in s:
            return 4
        if "tester link" in s or "comment the link" in s:
            return 5
        return 0
    steps = [st for j in jobs for st in j.get("steps", [])]
    failed = next((st for st in steps if st.get("conclusion") == "failure"), None)
    if failed:
        return bucket(failed["name"]), failed["name"], True
    if status == "completed" and conclusion not in (None, "success", "skipped", "neutral"):
        # cancelled or timed out (e.g. the runner was stopped mid-build): stay on the step it stopped at,
        # never "Done". Post-job clean-up steps run anyway, so they don't count.
        real = [st for st in steps if not st["name"].lower().startswith(("post ", "complete", "set up job", "remove the signing"))]
        stopped = next((st for st in real if st.get("conclusion") in ("cancelled", "timed_out")), None) \
            or next((st for st in reversed(real) if st.get("status") == "completed" and st.get("conclusion") != "skipped"), None)
        return (bucket(stopped["name"]) if stopped else 0), (stopped["name"] if stopped else conclusion), True
    if status == "completed":
        return 6, "Done", False
    cur = next((st for st in steps if st.get("status") == "in_progress"), None)
    if cur:
        return bucket(cur["name"]), cur["name"], False
    done = [st for st in steps if st.get("status") == "completed" and not st["name"].lower().startswith(("post ", "complete", "remove the signing"))]
    return (bucket(done[-1]["name"]) if done else 0), (done[-1]["name"] if done else "waiting for a worker"), False


PROBE_SCRIPT = r'''
for p in $(pgrep -x Runner.Worker); do
  d=$(readlink /proc/$p/exe 2>/dev/null)
  d=${d#*/actions-runners/}; d=${d%%/*}
  [ -n "$d" ] && echo "BUSY $d"
done
for p in $(pgrep -if 'claude'); do
  c=$(readlink /proc/$p/cwd 2>/dev/null)
  case "$c" in */actions-runners/*/_work*) d=${c#*/actions-runners/}; echo "CLAUDE ${d%%/*}";; esac
done
for p in $(pgrep -if 'chrom|playwright'); do
  c=$(readlink /proc/$p/cwd 2>/dev/null)
  case "$c" in */actions-runners/*/_work*) d=${c#*/actions-runners/}; echo "BROWSER ${d%%/*}";; esac
done
for f in /var/tmp/workshop-build-queue/*.json; do
  [ -f "$f" ] || continue
  pid=$(sed -n 's/.*"pid":\([0-9]*\).*/\1/p' "$f")
  [ -n "$pid" ] && [ -d "/proc/$pid" ] && echo "QUEUE $(basename "$f") $(tr -d '\n' < "$f")"
done
'''


def probe_pc():
    """Real-time look inside WSL: which runners run a job right now, and on which Claude / a browser runs."""
    res = {"busy": set(), "claude": set(), "browser": set(), "queue": set()}
    if not wsl_running():
        return res, False
    code, out = run(["wsl.exe", "-d", DISTRO, "--exec", "bash", "-c", PROBE_SCRIPT], timeout=15)
    for line in out.splitlines():
        if line.startswith("QUEUE "):
            res["queue"].add(line[6:].strip())   # "<ticket name> <json>": sorting the strings keeps the queue order
            continue
        parts = line.strip().split(" ", 1)
        if len(parts) == 2 and parts[0] in ("BUSY", "CLAUDE", "BROWSER"):
            res[{"BUSY": "busy", "CLAUDE": "claude", "BROWSER": "browser"}[parts[0]]].add("mani-pc-" + parts[1])
    return res, True


# ---------------------------------------------------------------- build queue (heavy builds one after another)
QUEUE_DIR = "/var/tmp/workshop-build-queue"
QUEUE_TOOL = os.path.join(HERE, "build-queue.sh")


def build_queue(probe):
    """The PC's build queue, oldest request first: [{ticket, repo, what, state, requested_at, started_at, run_id, run_url, position}]."""
    out = []
    for line in sorted(probe.get("queue") or []):
        name, _, js = line.partition(" ")
        try:
            t = json.loads(js)
        except ValueError:
            continue
        if not re.fullmatch(r"[0-9]{13}-[A-Za-z0-9._-]+\.json", name):
            continue
        out.append({"ticket": name[:-5], "repo": t.get("repo"), "what": t.get("what"), "state": t.get("state"),
                    "requested_at": t.get("requested_at"), "started_at": t.get("started_at"),
                    "run_id": t.get("run_id"), "run_url": t.get("run_url")})
    for i, t in enumerate(out):
        t["position"] = i + 1
    return out


def install_queue_tool():
    """Put build-queue.sh where the builds find it in WSL (/var/tmp/workshop-build-queue/queue.sh). Safe to repeat."""
    try:
        with open(QUEUE_TOOL, "rb") as f:
            # git on Windows may check .sh out with CRLF; bash can't run that ($'\r': command not found)
            b64 = base64.b64encode(f.read().replace(b"\r\n", b"\n")).decode()
    except OSError:
        return False
    code, _ = run(["wsl.exe", "-d", DISTRO, "-u", "root", "--exec", "bash", "-c", INSTALL_QUEUE_SCRIPT, "q", QUEUE_DIR, b64, GRADLE_CAP],
                  timeout=60)
    return code == 0


# Also caps Gradle for every user in WSL: ~/.gradle/gradle.properties wins over each app's own gradle.properties
# (Flutter's template asks for 8 GB), so an Android build stays near 2-3 GB (Kotlin compiles inside Gradle), and nothing stays in memory after it.
GRADLE_CAP = """# >>> workshop memory cap (managed by the Workshop dashboard)
org.gradle.jvmargs=-Xmx2g -XX:MaxMetaspaceSize=512m
org.gradle.daemon=false
org.gradle.workers.max=2
kotlin.compiler.execution.strategy=in-process
# <<< workshop memory cap"""

INSTALL_QUEUE_SCRIPT = r'''
set -e
D="$1"
mkdir -p "$D" && chmod 1777 "$D"
echo "$2" | base64 -d | tr -d '\r' > "$D/.queue.sh.new" && bash -n "$D/.queue.sh.new" && chmod 755 "$D/.queue.sh.new" && mv -f "$D/.queue.sh.new" "$D/queue.sh"
CAP="$3"
for h in /home/* /root; do
  [ -d "$h" ] || continue
  u=$(stat -c %U "$h")
  mkdir -p "$h/.gradle"; f="$h/.gradle/gradle.properties"; touch "$f"
  sed -i '/^# >>> workshop memory cap/,/^# <<< workshop memory cap/d' "$f"
  printf '%s\n' "$CAP" >> "$f"
  chown "$u" "$h/.gradle" "$f" 2>/dev/null || true
done
'''


# ---------------------------------------------------------------- coordinator: takes in requests, queues them, releases one by one
# Everything here comes from evidence: GitHub runs (release lane) and the PC's queue tickets. Nothing is guessed.
_coord_lock = threading.Lock()
_coord = {"tickets": {}, "logged": set(), "built": {}, "done_ids": set(), "cancelled": set(), "log": [], "done": [], "loaded": False}
COORD_FILE = os.path.join(HERE, "coordinator.json")


def _coord_load():
    if _coord["loaded"]:
        return
    _coord["loaded"] = True
    try:
        with open(COORD_FILE, encoding="utf-8") as f:
            d = json.load(f)
        _coord["log"], _coord["done"] = d.get("log", [])[-60:], d.get("done", [])[-40:]
        _coord["done_ids"] = {x.get("key") for x in _coord["done"]}
        _coord["logged"] = set(d.get("logged", []))
    except (OSError, ValueError):
        pass


def _coord_save():
    try:
        with open(COORD_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"log": _coord["log"][-60:], "done": _coord["done"][-40:], "logged": sorted(_coord["logged"])[-400:]}, f)
        os.replace(COORD_FILE + ".tmp", COORD_FILE)
    except OSError:
        pass


def _say(text, at=None, key=None):
    if key:
        if key in _coord["logged"]:
            return False
        _coord["logged"].add(key)
    _coord["log"].append({"at": at or datetime.now(timezone.utc).isoformat(), "text": text})
    _coord["log"] = _coord["log"][-60:]
    return True


def _rel_what(t):
    w = (t.get("workflow") or "").lower()
    kind = "Promote" if "promote" in w else "Publish"
    return f"{kind} ({t['track']})" if t.get("track") else kind


def coordinator(tasks, queue):
    """One view of the pipeline: requests -> queue -> building now -> done. Also a plain-words log of what happened."""
    rel = [t for t in tasks if t.get("lane") == "release"]
    with _coord_lock:
        _coord_load()
        now = datetime.now(timezone.utc)
        cur = {q["ticket"]: q for q in queue}
        in_q = {q["run_id"]: q for q in queue if q.get("run_id")}
        head = queue[0] if queue else None
        # requests that GitHub has but that have not reached the queue yet
        for t in rel:
            if t["status"] != "completed":
                where = f"queued #{in_q[t['id']]['position']}" if t["id"] in in_q else "getting a worker ready"
                _say(f"{t['repo']}: {_rel_what(t)} requested, {where}.", t.get("created_at"), key=f"req-{t['id']}")
        # queue changes
        for name, q in cur.items():
            if name not in _coord["tickets"] and not (q.get("run_id") and f"req-{q['run_id']}" in _coord["logged"] and q["state"] == "building"):
                _say(f"{q['repo']}: {q['what']} joined the queue at #{q['position']}"
                     + (f", behind {head['repo']}." if head and head is not q else "."), key=f"join-{name}")
            if q["state"] == "building":
                waiting = len(queue) - 1
                _say(f"Starting {q['repo']}: {q['what']}." + (f" {waiting} waiting." if waiting else ""), key=f"start-{name}")
        for name, q in list(_coord["tickets"].items()):
            if name in cur:
                continue
            nxt = f" Next: {head['repo']}." if head else ""
            if name in _coord["cancelled"]:
                _say(f"Cancelled {q['repo']}: {q['what']}.{nxt}", key=f"end-{name}")
                _coord["done"].append({"key": f"t-{name}", "repo": q["repo"], "what": q["what"], "at": now.isoformat(),
                                       "outcome": "cancelled", "detail": "Cancelled from the dashboard", "url": q.get("run_url")})
                _coord["done_ids"].add(f"t-{name}")
                if q.get("run_id"):
                    _coord["done_ids"].add(f"r-{q['run_id']}")
            elif q.get("run_id"):
                _coord["built"][q["run_id"]] = now.isoformat()
                _say(f"{q['repo']}: build finished, sending it to Google Play.{nxt}", key=f"end-{name}")
            else:
                _say(f"{q['repo']}: {q['what']} finished.{nxt}", key=f"end-{name}")
                _coord["done"].append({"key": f"t-{name}", "repo": q["repo"], "what": q["what"], "at": now.isoformat(),
                                       "outcome": "finished", "detail": "Merge check done (result on the PR)", "url": None})
                _coord["done_ids"].add(f"t-{name}")
        _coord["tickets"] = cur
        _coord["cancelled"] &= set(cur)
        # finished releases (from GitHub, so success / failure is real)
        for t in rel:
            k = f"r-{t['id']}"
            if t["status"] != "completed" or k in _coord["done_ids"]:
                continue
            ok = t.get("conclusion") == "success"
            outcome = "ok" if ok else ("cancelled" if t.get("conclusion") == "cancelled" and not t.get("error") else "failed")
            detail = (f"Released to {t['track']}" + (f", versionCode {t['version_code']}" if t.get("version_code") else "")) if ok                 else (t.get("error") or f"Stopped at: {t.get('step')}")
            _coord["done"].append({"key": k, "repo": t["repo"], "what": _rel_what(t), "at": now.isoformat(),
                                   "outcome": outcome, "detail": detail, "url": t.get("url")})
            _coord["done_ids"].add(k)
            _say(f"{t['repo']}: " + (detail + "." if ok else f"{_rel_what(t)} {'cancelled' if outcome == 'cancelled' else 'failed'}: {detail}."),
                 key=f"fin-{t['id']}")
        _coord["done"] = _coord["done"][-40:]
        requests, finishing = [], []
        for t in rel:
            if t["status"] == "completed" or t["id"] in in_q:
                continue
            item = {"repo": t["repo"], "what": _rel_what(t), "requested_at": t.get("created_at"), "run_id": t["id"],
                    "url": t.get("url"), "step": t.get("step"), "rel_stage": t.get("rel_stage")}
            (finishing if t["id"] in _coord["built"] or (t.get("rel_stage") or 0) >= 4 else requests).append(item)
        cutoff = (now - timedelta(hours=18)).isoformat()
        done = [d for d in reversed(_coord["done"]) if d["at"] >= cutoff][:12]
        out = {"requests": sorted(requests, key=lambda x: x["requested_at"] or ""), "finishing": finishing, "done": done,
               "log": list(reversed(_coord["log"][-14:]))}
        _coord_save()
        return out


def cancel_build(body, token):
    """Cancel one build in the queue: the GitHub run (when it is one) and the ticket on the PC."""
    ticket = str(body.get("ticket") or "")
    if not re.fullmatch(r"[0-9]{13}-[A-Za-z0-9._-]+", ticket):
        return 400, {"message": "Which build?"}
    repo, run_id = body.get("repo"), body.get("run_id")
    msg = []
    if run_id and str(run_id).isdigit() and repo in release_repos():
        code, res = gh_send("POST", f"repos/{full(repo)}/actions/runs/{int(run_id)}/cancel", token)
        if code in (202, 204):
            msg.append("GitHub is stopping the run.")
        elif code == 409:
            msg.append("The run had already finished.")
        else:
            msg.append("GitHub refused: " + str(res.get("message")))
    ok = cancel_ticket(ticket)
    if ok or msg:
        with _coord_lock:
            _coord["cancelled"].add(ticket)
    if ok:
        msg.append("Taken out of the build queue.")
    if not msg:
        return 502, {"message": "Your PC did not answer, so the build was not cancelled."}
    return 200, {"message": "Cancelled. " + " ".join(msg)}


def cancel_ticket(ticket):
    """Drop <ticket>.cancel next to the ticket in WSL; the waiting or building step sees it within seconds."""
    if not re.fullmatch(r"[0-9]{13}-[A-Za-z0-9._-]+", ticket or ""):
        return False
    code, out = run(["wsl.exe", "-d", DISTRO, "--exec", "bash", f"{QUEUE_DIR}/queue.sh", "cancel", ticket], timeout=20)
    return code == 0 and "cancelled" in out


def active_runner(jobs):
    """The worker that is doing this run's work now: the in-progress job's runner (not the router that already finished).
    Falls back to the last job that had a worker."""
    live = [j for j in jobs if j["status"] == "in_progress" and j.get("runner")]
    work = [j for j in live if j["name"] != "route"] or live
    if work:
        return work[0]["runner"]
    had = [j for j in jobs if j.get("runner")]
    return had[-1]["runner"] if had else None


def group_by_issue(tasks):
    """One row per issue / PR: the active run is the row, other runs for it go into row["others"].
    duplicate = two runs really working on the same issue at the same time (both on a worker)."""
    out, by = [], {}
    rank = lambda t: (t.get("status") == "in_progress" and bool(t.get("runner")), t.get("status") == "in_progress", t.get("created_at") or "")
    for t in tasks:
        ln = t.get("link")
        key = (t["repo"], ln["number"]) if (t.get("lane") != "release" and ln and ln.get("number")) else None
        if key is None:
            out.append(t)
            continue
        by.setdefault(key, []).append(t)
    for key, group in by.items():
        group.sort(key=rank, reverse=True)
        head = dict(group[0])
        rest = group[1:]
        head["others"] = [{"id": o.get("id"), "workflow": o.get("workflow"), "status": o.get("status"), "label": o.get("label"),
                           "trigger": o.get("trigger"), "runner": o.get("runner"), "url": o.get("url")} for o in rest]
        working = [g for g in group if g.get("status") == "in_progress" and g.get("runner")]
        head["duplicate"] = len(working) > 1
        out.append(head)
    out.sort(key=lambda t: t.get("created_at") or "")
    return out


CLAUDE_APP_SLUGS = ("claude", "claude-code", "anthropic-claude")


def context_api(kind, q):
    """Read-only lookups for the Org > Repo > Branch switcher. Blocked owners are never called (guard_path)."""
    token = token_cached()
    blocked = settings()["blocked_owners"]
    if kind == "owners":
        me = gh_get("user", token)
        orgs = gh_get("user/orgs?per_page=100", token)
        owners = [{"login": me["login"], "type": "User", "you": True}] + [{"login": o["login"], "type": "Organization"} for o in orgs]
        known = {o["login"].lower() for o in owners}
        for b in blocked:      # listed so Mani sees them, never looked up
            if b.lower() not in known:
                owners.append({"login": b, "type": "?"})
        for o in owners:
            o["blocked"] = o["login"].lower() in {b.lower() for b in blocked}
        return {"owners": owners}
    owner = q.get("owner", "")
    guard_path(f"users/{owner}")
    if kind == "repos":
        me = gh_get("user", token)["login"]
        path = "user/repos?affiliation=owner&per_page=100&sort=pushed" if owner.lower() == me.lower() else f"orgs/{owner}/repos?per_page=100&sort=pushed"
        rs = gh_get(path, token)
        return {"repos": [{"name": r["name"], "full": r["full_name"], "private": r["private"], "default_branch": r["default_branch"],
                           "pushed_at": r.get("pushed_at"), "archived": r.get("archived"),
                           "key": r["name"] if r["owner"]["login"] == OWNER else r["full_name"],
                           "watched": (r["name"] if r["owner"]["login"] == OWNER else r["full_name"]) in REPOS}
                          for r in rs if r["owner"]["login"].lower() == owner.lower()]}
    repo = q.get("repo", "")
    fr = f"{owner}/{repo}"
    guard_path(f"repos/{fr}")
    if kind == "branches":
        info = gh_get(f"repos/{fr}", token)
        default = info["default_branch"]
        query = ('query($o:String!,$n:String!){repository(owner:$o,name:$n){refs(refPrefix:"refs/heads/",first:30,'
                 'orderBy:{field:TAG_COMMIT_DATE,direction:DESC}){nodes{name target{... on Commit{committedDate}}}}}}')
        code, res = gh_send("POST", "graphql", token, {"query": query, "variables": {"o": owner, "n": repo}})
        nodes = (((res or {}).get("data") or {}).get("repository") or {}).get("refs", {}).get("nodes", []) if code == 200 else []
        names = [n["name"] for n in nodes]
        dates = {n["name"]: (n.get("target") or {}).get("committedDate") for n in nodes}
        order = [default] + sorted([n for n in names if n != default], key=lambda n: dates.get(n) or "", reverse=True)
        return {"default": default, "branches": [{"name": n, "default": n == default, "date": dates.get(n)} for n in order]}
    if kind == "ready":
        return ready_check(owner, repo, token)
    raise ValueError("unknown lookup")


def ready_check(owner, repo, token):
    """Can the Workshop flow run on this repo? Read-only checks with what Mani has to do for each missing piece."""
    fr = f"{owner}/{repo}"
    info = gh_get(f"repos/{fr}", token)
    default = info["default_branch"]
    try:
        wfs = {w["name"] for w in gh_get(f"repos/{fr}/contents/.github/workflows?ref={default}", token)}
    except Exception:  # noqa: BLE001
        wfs = set()
    try:
        root = {x["name"] for x in gh_get(f"repos/{fr}/contents?ref={default}", token)}
    except Exception:  # noqa: BLE001
        root = set()
    android = bool(root & {"android", "capacitor.config.json", "capacitor.config.ts", "build.gradle", "settings.gradle"})
    checks = []
    for wf in ("claude-issue-autofix.yml", "claude-mention.yml", "pr-screenshots.yml"):
        checks.append({"id": wf, "label": f"{wf} on {default}", "ok": wf in wfs, "fix": "fact",
                       "help": "Fact only. The dashboard doesn't add workflow files."})
    if android:
        has = {"play-release.yml", "play-promote.yml"} <= wfs
        checks.append({"id": "play", "label": "Play Store workflows (Android app)", "ok": has, "fix": "manual",
                       "help": "Use the play-store-publish setup for this app (signing key and Play account are needed)."})
    # Claude GitHub App: is this repo among its installation's repositories?
    app_ok, inst_url = None, "https://github.com/apps/claude/installations/new"
    try:
        insts = gh_get("user/installations?per_page=100", token).get("installations", [])
        inst = next((i for i in insts if i.get("app_slug") in CLAUDE_APP_SLUGS and i["account"]["login"].lower() == owner.lower()), None)
        if inst:
            inst_url = inst.get("html_url") or inst_url
            if inst.get("repository_selection") == "all":
                app_ok = True
            else:
                rs = gh_get(f"user/installations/{inst['id']}/repositories?per_page=100", token).get("repositories", [])
                app_ok = any(r["full_name"].lower() == fr.lower() for r in rs)
        else:
            app_ok = False
    except Exception:  # noqa: BLE001
        app_ok = None
    app_detail = ""
    if app_ok is not True:
        # this token may not see app installations; evidence instead: has claude[bot] commented in this repo?
        try:
            cs = gh_get(f"repos/{fr}/issues/comments?per_page=50&sort=created&direction=desc", token)
            if any((c.get("user") or {}).get("login") == "claude[bot]" for c in cs):
                app_ok, app_detail = True, "seen: claude[bot] commented here"
            else:
                app_ok, app_detail = None, "can't check with this token, and no claude[bot] activity seen here yet"
        except Exception:  # noqa: BLE001
            pass
    checks.append({"id": "app", "detail": app_detail, "label": "Claude GitHub App installed on this repo", "ok": app_ok, "fix": "manual", "url": inst_url,
                   "help": "Open the Claude app's installation page and add this repository to it."})
    try:
        secrets = {x["name"] for x in gh_get(f"repos/{fr}/actions/secrets?per_page=100", token).get("secrets", [])}
        sec_ok = "CLAUDE_CODE_OAUTH_TOKEN" in secrets or "ANTHROPIC_API_KEY" in secrets
    except Exception:  # noqa: BLE001
        sec_ok = None
    checks.append({"id": "secret", "label": "CLAUDE_CODE_OAUTH_TOKEN secret (checked by name only)", "ok": sec_ok, "fix": "manual",
                   "url": f"https://github.com/{fr}/settings/secrets/actions/new",
                   "help": "On your PC run: claude setup-token  — then add the token as a repository secret named CLAUDE_CODE_OAUTH_TOKEN."})
    try:
        rn = gh_get(f"repos/{fr}/actions/runners", token).get("runners", [])
        online = [r["name"] for r in rn if r["status"] == "online"]
    except Exception:  # noqa: BLE001
        online = None
    checks.append({"id": "runners", "label": "Self-hosted runners online", "ok": bool(online) if online is not None else None,
                   "detail": ", ".join(online or []), "fix": "manual",
                   "url": f"https://github.com/{fr}/settings/actions/runners/new?arch=x64&os=linux",
                   "help": f"On your PC (PowerShell, as you): wsl -d Ubuntu -u runner -- bash ~/add-runner.sh {owner} {repo}  — or follow the page's 'New self-hosted runner' steps inside WSL Ubuntu."})
    return {"repo": fr, "default_branch": default, "android": android, "checks": checks, "ready": all(c["ok"] for c in checks)}


def flows():
    with state_lock:
        snap = state["snapshot"]
    if not snap:
        return {"tasks": [], "runners": []}
    token = token_cached()
    probe_f = pool.submit(probe_pc)

    # fresh list of runs from GitHub every call (ETag answers are free), so new/queued tasks show within ~2 s
    def latest(repo):
        try:
            return repo, gh_get(f"repos/{full(repo)}/actions/runs?per_page=10", token).get("workflow_runs", [])
        except Exception:  # noqa: BLE001
            return repo, []
    fresh_runs = dict(pr_pool.map(latest, REPOS)) if token else {}
    probe, wsl_up = probe_f.result()

    titles = {}
    for x in snap["runs"]:
        if x.get("link"):
            titles[(x["repo"], x["title"])] = x["link"]
    issue_maps = {r: issue_cache.get(r, (0, {}))[1] for r in REPOS}

    tasks = []
    now_ = datetime.now(timezone.utc)
    for repo, runs in fresh_runs.items():
        for r in runs:
            rel = is_release_wf(r["name"], r.get("path"))
            wf_name = ((r.get("path") or "") + " " + r["name"]).lower()
            if r["status"] == "completed" and not (rel and (now_ - parse_time(r["updated_at"])).total_seconds() < 900):
                continue
            if rel:
                # Play releases get their own lane, built from the real job steps
                try:
                    jobs = run_jobs(repo, r, token)
                except Exception:  # noqa: BLE001
                    jobs = []
                runner = next((j["runner"] for j in jobs if j.get("runner")), None)
                idx, step, failed = release_stage(jobs, r["status"], r["conclusion"])
                info = release_info(repo, r, token) if r["status"] == "completed" else {}
                started = parse_time(r.get("run_started_at") or r["created_at"])
                end = parse_time(r["updated_at"]) if r["status"] == "completed" else now_
                tasks.append({"lane": "release", "id": r["id"], "repo": repo, "workflow": r["name"],
                              "title": (r.get("head_commit") or {}).get("message", "").split("\n")[0][:120] or r.get("display_title"),
                              "commit": r["head_sha"][:7], "runner": runner, "status": r["status"], "conclusion": r["conclusion"],
                              "rel_stage": idx, "step": step, "failed": failed, "label": "Promoting release" if "promote" in wf_name else "Deploying live" if ("live deploy" in wf_name or DEPLOY_WF in wf_name)
                              else "Test build (nothing uploaded)" if is_test_build(r) else "Building release",
                              "detail": step, "claude": False, "claude_now": False, "stage": 3, "link": None,
                              "created_at": r["created_at"], "running_s": int((end - started).total_seconds()), "url": r["html_url"],
                              "version_code": info.get("version_code"), "version_name": info.get("version_name"),
                              "track": info.get("track"), "tester_link": info.get("tester_link"), "trigger": r["event"],
                              "closed_url": info.get("closed_url"), "store_url": info.get("store_url"), "review": info.get("review"),
                              "error": info.get("error") or (info.get("failed_step") and "Failed at: " + info["failed_step"])})
                continue
            try:
                jobs = run_jobs(repo, r, token)
            except Exception:  # noqa: BLE001
                jobs = []
            runner = active_runner(jobs)
            obj = {"workflow": r["name"], "status": r["status"], "conclusion": r["conclusion"], "jobs": jobs}
            claude_step_running = any(s_["status"] == "in_progress" and "claude" in s_["name"].lower()
                                      for j in jobs for s_ in j.get("steps", []))
            live_lines = runner_log(runner, 2500).get("lines", []) if runner and (runner in probe["claude"] or claude_step_running) else None
            idx, label, det, failed = task_stage(obj, live_lines)
            cs = claude_stage({**obj, "created_at": r["created_at"]}, live_lines)
            link = None
            if r.get("pull_requests"):
                n = r["pull_requests"][0]["number"]
                link = {"kind": "PR", "number": n, "url": f"https://github.com/{full(repo)}/pull/{n}"}
            else:
                link = titles.get((repo, r.get("display_title"))) or issue_maps[repo].get(r.get("display_title"))
            started = parse_time(r.get("run_started_at") or r["created_at"])
            who = (r.get("triggering_actor") or r.get("actor") or {}).get("login", "")
            what = {"issue_comment": "comment", "issues": "issue opened/labelled", "pull_request": "PR update",
                    "workflow_dispatch": "started by hand", "push": "push"}.get(r["event"], r["event"])
            when_ = parse_time(r["created_at"]).astimezone().strftime("%H:%M")
            trigger = f"{what} by {who} at {when_}" if who else f"{what} at {when_}"
            if cs is not None:
                issue_n = link["number"] if link and link.get("kind") == "Issue" else None
                trigger = claude_trigger(repo, r, issue_n, token) if token else trigger
            tasks.append({"trigger": trigger, "event": r["event"],"id": r["id"], "repo": repo, "workflow": r["name"], "title": r.get("display_title"),
                          "link": link, "runner": runner, "status": r["status"], "stage": idx, "label": label,
                          "detail": det, "failed": failed, "claude": "claude" in r["name"].lower(),
                          "claude_now": runner in probe["claude"], "created_at": r["created_at"],
                          "running_s": int((datetime.now(timezone.utc) - started).total_seconds()), "url": r["html_url"]})
            if cs is not None:
                tasks[-1].update(track=CLAUDE_TRACK, tstage=cs["tstage"], label=cs["label"], sub=cs["sub"], phase=cs["phase"],
                                 ev_at=cs["ev_at"], ev_src=cs["ev_src"], claude_step=cs["claude_step"],
                                 detail=cs["sub"] or det)
    # Claude tasks the PC runs itself (agent.py, no GitHub Actions)
    if "agent" in sys.modules:
        try:
            tasks.extend(sys.modules["agent"].live_tasks())
        except Exception:  # noqa: BLE001
            pass
    # a queued run for the same issue + workflow as a running one is waiting its turn (workflow concurrency)
    for t in tasks:
        if t["status"] != "in_progress" and not t["runner"]:
            twin = next((o for o in tasks if o is not t and o["repo"] == t["repo"] and o["workflow"] == t["workflow"]
                         and o["title"] == t["title"] and o["status"] == "in_progress"), None)
            if twin:
                t["detail"] = "waits for the run above to finish (one run per issue at a time)"
                t["label"] = "Waiting its turn"

    # runner and GitHub disagree? trust the runner and say GitHub is behind
    for t in tasks:
        if on_github(t.get("runner")):
            t["where"] = "github"      # nothing on the PC to compare with: GitHub's own steps are the status
            continue
        if t.get("lane") != "release" and not t.get("agent") and t["runner"] and t["status"] == "in_progress" and wsl_up and t["runner"] not in probe["busy"]:
            t.update(stage=4, label="Finishing", sub="The PC finished this job", detail="the PC finished this job; GitHub hasn't caught up yet",
                     gh_delayed=True, claude_step=False, ev_src="PC: no job process on " + t["runner"], ev_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    known = {t["runner"] for t in tasks if t["runner"] and not t.get("agent")}
    for name in sorted(probe["busy"] - known):
        repo = next((x["repo"] for x in snap["runners"] if x["name"] == name), "?")
        # GitHub still says "queued" but the PC already started it: it's that job, on this worker
        waiting = next((t for t in tasks if t["repo"] == repo and not t["runner"] and t["status"] != "completed"), None)
        if waiting:
            ev, _m = claude_events(runner_log(name, 2500).get("lines", [])) if name in probe["claude"] else ([], [])
            waiting.update(runner=name, status="in_progress", gh_delayed=True,
                           stage=3 if name in probe["claude"] else 2,
                           label=(SUB.get(ev[-1][1], "Working") if ev else "Claude started") if name in probe["claude"] else "On runner",
                           claude_now=name in probe["claude"], claude_step=name in probe["claude"],
                           ev_at=(ev[-1][0] if ev else None), ev_src=("Claude tool call: " + ev[-1][2]) if ev else "PC: job process running",
                           detail="the PC picked it up; GitHub hasn't updated yet")
            continue
        tasks.append({"id": None, "repo": repo, "workflow": "Job", "title": "Job started on the PC", "link": None,
                      "runner": name, "status": "in_progress",
                      "stage": 3 if name in probe["claude"] else 2,
                      "label": "Status unknown", "ev_src": "PC: a job process is running; GitHub hasn't said which job",
                      "detail": "GitHub hasn't reported which job this is yet", "failed": False,
                      "claude": name in probe["claude"], "claude_now": name in probe["claude"],
                      "created_at": datetime.now(timezone.utc).isoformat(), "running_s": None, "url": None,
                      "gh_delayed": True})
    # one rule for "Claude is working", used by every part of the picture:
    # the worker really runs a job (PC) AND (a Claude process is there OR GitHub says the Claude step is running)
    claude_on = set()
    for t in tasks:
        if t.get("lane") == "release" or t.get("agent"):
            continue
        r_ = t.get("runner")
        t["claude_now"] = bool(r_ and r_ in probe["busy"] and (r_ in probe["claude"] or t.get("claude_step")))
        if t["claude_now"]:
            claude_on.add(r_)
            if t.get("stage", 0) < 3:
                t["stage"] = 3
    # new tasks GitHub hasn't started yet (watchdog), unless a real job for them is already listed
    for wt in watchdog_tasks():
        if not any(t["repo"] == wt["repo"] and t["title"] == wt["title"] for t in tasks):
            tasks.append(wt)
    tasks.sort(key=lambda t: t["created_at"])
    tasks = group_by_issue(tasks)
    bq = build_queue(probe)
    runners = [{"name": x["name"], "repo": x["repo"], "status": x["status"],
                "busy": x["name"] in probe["busy"], "claude": x["name"] in claude_on,
                "browser": x["name"] in probe["browser"]} for x in snap["runners"]]
    return {"tasks": tasks, "stages": STAGES, "claude_track": CLAUDE_TRACK, "stale_s": STALE_S, "rel_stages": REL_STAGES, "runners": runners, "wsl_up": wsl_up,
            "build_queue": bq, "coordinator": coordinator(tasks, bq),
            "checked_at": datetime.now(timezone.utc).isoformat()}


# ---------------------------------------------------------------- watchdog: new issues GitHub didn't start
SETTINGS_FILE = os.path.join(HERE, "settings.json")
WATCH_FILE = os.path.join(HERE, "watchdog.json")
_watch_lock = threading.Lock()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)


def settings():
    # auto_retry stays off until Mani switches it on: it lets the dashboard add the claude label by itself
    st = {"auto_retry": False, "default_model": "sonnet", **load_json(SETTINGS_FILE, {})}
    pm = st.get("plan_mode") if isinstance(st.get("plan_mode"), dict) else {}
    st["blocked_owners"] = st["blocked_owners"] if isinstance(st.get("blocked_owners"), list) else list(DEFAULT_BLOCKED)
    st["watched"] = [w for w in (st.get("watched") or []) if isinstance(w, str) and "/" in w]
    ctx = st.get("context") if isinstance(st.get("context"), dict) else {}
    st["context"] = {"owner": ctx.get("owner") or None, "repo": ctx.get("repo") or None, "branch": ctx.get("branch") or None}
    st["plan_mode"] = {"global": "off" if pm.get("global") == "off" else "on",
                       "apps": {r: (pm.get("apps") or {}).get(r, "inherit") for r in REPOS}}
    st.pop("plan_first", None)
    return st


def plan_mode_for(repo, st=None):
    """Effective plan mode of an app: its own setting, or the global one when it inherits."""
    pm = (st or settings())["plan_mode"]
    v = pm["apps"].get(repo, "inherit")
    return pm["global"] if v not in ("on", "off") else v


def public_settings():
    st = settings()
    return {"default_model": st["default_model"], "plan_mode": st["plan_mode"],
            "plan_mode_effective": {r: plan_mode_for(r, st) for r in REPOS},
            "blocked_owners": st["blocked_owners"], "watched": st["watched"], "context": st["context"],
            "repos": list(REPOS), "owner": OWNER}


def apply_watched():
    """REPOS = the 4 apps + repos Mani chose to watch (owner/name), never one of a blocked owner."""
    st = settings()
    blocked = {b.lower() for b in st["blocked_owners"]}
    want = CORE_REPOS + [w for w in st["watched"] if w.split("/")[0].lower() not in blocked and w not in CORE_REPOS]
    REPOS[:] = want


apply_watched()   # at import: REPOS = the 4 apps + watched repos from settings.json


def repo_plan_variable(repo, token):
    """What GitHub really has: the repo variable CLAUDE_PLAN_MODE (None = missing, which the workflow treats as on)."""
    code, res = gh_send("GET", f"repos/{full(repo)}/actions/variables/CLAUDE_PLAN_MODE", token)
    return res.get("value") if code == 200 else None


def set_repo_plan_variable(repo, mode, token):
    code, res = gh_send("PATCH", f"repos/{full(repo)}/actions/variables/CLAUDE_PLAN_MODE", token,
                        {"name": "CLAUDE_PLAN_MODE", "value": mode})
    if code == 404:
        code, res = gh_send("POST", f"repos/{full(repo)}/actions/variables", token, {"name": "CLAUDE_PLAN_MODE", "value": mode})
    return code in (201, 204), (res or {}).get("message")


MODEL_LABELS = {"opus": ("model:opus", "5319E7", "Claude Opus: best for hard features, slower"),
                "sonnet": ("model:sonnet", "1D76DB", "Claude Sonnet: balanced default"),
                "haiku": ("model:haiku", "0E8A16", "Claude Haiku: fastest, for small fixes")}
FLOW_LABELS = {"approved": ("0E8A16", "Plan approved: build it"), "needs-approval": ("FBCA04", "A task plan is waiting for approval")}
_labels_ok = set()


def ensure_label(repo, name, token):
    """Create a label in the repo if it is missing (once per server run)."""
    if (repo, name) in _labels_ok:
        return
    from urllib.parse import quote
    code, _ = gh_send("GET", f"repos/{full(repo)}/labels/{quote(name)}", token)
    if code == 404:
        color, desc = (MODEL_LABELS.get(name[6:], (None, "5319E7", ""))[1:] if name.startswith("model:") else FLOW_LABELS.get(name, ("BFD4F2", "")))
        gh_send("POST", f"repos/{full(repo)}/labels", token, {"name": name, "color": color, "description": desc})
    _labels_ok.add((repo, name))


def latest_plan(comments):
    """Newest comment that starts with '## Task plan' (the spec Mani approves)."""
    for c in reversed(comments or []):
        if (c.get("body") or "").lstrip().startswith("## Task plan"):
            return c
    return None


def watch_new_issue(repo, number, title, created_at):
    with _watch_lock:
        w = load_json(WATCH_FILE, {})
        w.setdefault(f"{repo}#{number}", {"repo": repo, "number": number, "title": title, "created_at": created_at,
                                          "state": "received", "retried": False})
        save_json(WATCH_FILE, w)


def watchdog_scan():
    """Every 30 s: find issues opened by the owner in the last hour and check that GitHub started work for them."""
    token = token_cached()
    if not token:
        return
    now = datetime.now(timezone.utc)
    with _watch_lock:
        w = load_json(WATCH_FILE, {})
    # pick up issues opened on GitHub too (events are current even when the issue list lags)
    for repo in REPOS:
        try:
            for ev in gh_get(f"repos/{full(repo)}/issues/events?per_page=50", token):
                it = ev.get("issue") or {}
                if ("pull_request" in it or not it.get("number") or it.get("user", {}).get("login") != OWNER
                        or (now - parse_time(it["created_at"])).total_seconds() > 3600):
                    continue
                w.setdefault(f"{repo}#{it['number']}", {"repo": repo, "number": it["number"], "title": it["title"],
                                                         "created_at": it["created_at"], "state": "received", "retried": False})
        except Exception:  # noqa: BLE001
            pass
    for key, e in w.items():
        if e["state"] in ("started", "done", "closed") or (now - parse_time(e["created_at"])).total_seconds() > 3 * 3600:
            continue
        repo, n = e["repo"], e["number"]
        try:
            issue = gh_get(f"repos/{full(repo)}/issues/{n}", token)
            if issue["state"] != "open":
                e["state"] = "closed"; continue
            runs = gh_get(f"repos/{full(repo)}/actions/runs?per_page=30", token).get("workflow_runs", [])
            started = any(r.get("display_title") == issue["title"] and r["name"] == "Claude auto-fix issues"
                          and r.get("conclusion") != "skipped" for r in runs)
            prs = gh_get(f"repos/{full(repo)}/pulls?state=all&head={OWNER}:claude/issue-{n}", token)
            comments = gh_get(f"repos/{full(repo)}/issues/{n}/comments?per_page=30", token)
            bot = any(c["user"]["login"] == "claude[bot]" for c in comments)
            pc = "agent" in sys.modules and sys.modules["agent"].knows(repo, n)
            if started or prs or bot or pc:
                e["state"] = "started"; continue
            age_s = (now - parse_time(e["created_at"])).total_seconds()
            if age_s < 180:
                e["state"] = "received"; continue
            e["state"] = "not_started"
            has_label = any(l["name"] == "claude" for l in issue.get("labels", []))
            if settings()["auto_retry"] and not e["retried"] and not has_label:
                code, _ = gh_send("POST", f"repos/{full(repo)}/issues/{n}/labels", token, {"labels": ["claude"]})
                e["retried"] = code == 200
                e["retried_at"] = now.isoformat()
                if code == 200:
                    e["state"] = "retrying"
        except Exception as ex:  # noqa: BLE001
            e["error"] = str(ex)
    with _watch_lock:
        save_json(WATCH_FILE, w)


def watchdog_loop():
    while True:
        try:
            watchdog_scan()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(30)


def watchdog_tasks():
    """Tasks for the Live view: issues waiting for GitHub to start them."""
    w = load_json(WATCH_FILE, {})
    out = []
    for e in w.values():
        if e["state"] not in ("received", "not_started", "retrying"):
            continue
        det = {"received": "GitHub received the task; waiting for it to start a job",
               "not_started": "GitHub didn't start this after 3 minutes. Press Start Claude to retry"
                              + (" (auto-retry is off)" if not settings()["auto_retry"] else ""),
               "retrying": "GitHub didn't start this, so the dashboard added the claude label to retry"}[e["state"]]
        out.append({"id": None, "issue": e["number"], "repo": e["repo"], "workflow": "New task", "title": e["title"],
                    "link": {"kind": "Issue", "number": e["number"],
                             "url": f"https://github.com/{full(e['repo'])}/issues/{e['number']}"},
                    "runner": None, "status": "received", "stage": 0,
                    "label": {"received": "Received", "not_started": "Not started", "retrying": "Retrying"}[e["state"]],
                    "detail": det, "failed": e["state"] == "not_started", "claude": True, "claude_now": False,
                    "created_at": e["created_at"], "running_s": int((datetime.now(timezone.utc) - parse_time(e["created_at"])).total_seconds()),
                    "url": None, "watch": e["state"], "trigger": "new task"})
    return out


# ---------------------------------------------------------------- Play Store releases
_release_info = {}  # run id -> {"version_code", "tester_link"} parsed once from a finished run's log


RELEASE_REPOS = ["little-kitchen", "muddy-paws-spa", "Book", "Lapi", "workshop-agent", "agents-workshop"]   # always show a Releases card (with Publish)


def release_repos():
    """Apps with a Releases card: the watched apps, plus the Workshop Agent phone app (published like the others,
    but not one of the apps Claude builds features in, so it is not in REPOS)."""
    return REPOS + [r for r in RELEASE_REPOS if r not in REPOS]
_pending_pr = {}   # repo -> (checked_at, PR number that adds play-release.yml, or None)


def pending_release_pr(repo, token):
    """The open PR that adds play-release.yml, so the card can say which PR to merge (cached 5 min)."""
    cached = _pending_pr.get(repo)
    if cached and time.time() - cached[0] < 300:
        return cached[1]
    found = None
    try:
        for p in gh_get(f"repos/{full(repo)}/pulls?state=open&per_page=50", token):
            files = gh_get(f"repos/{full(repo)}/pulls/{p['number']}/files?per_page=100", token)
            if any(f["filename"].endswith(".github/workflows/play-release.yml") for f in files):
                found = p["number"]
                break
    except Exception:  # noqa: BLE001
        pass
    _pending_pr[repo] = (time.time(), found)
    return found


def on_main(repo, path, token):
    try:
        gh_get(f"repos/{full(repo)}/contents/{path}?ref=main", token)
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def release_summary(repo, token):
    """Latest run of play-release.yml (and play-promote.yml) for a repo, plus whether Publish is allowed right now."""
    import re
    has_rel = on_main(repo, ".github/workflows/play-release.yml", token)
    if not has_rel and repo not in RELEASE_REPOS:
        return None
    has_promote = on_main(repo, ".github/workflows/play-promote.yml", token)
    main = gh_get(f"repos/{full(repo)}/commits/main", token)
    out = {"repo": repo, "workflow": "Play Store release", "on_main": has_rel, "has_promote": has_promote, "run": None,
           "main_sha": main["sha"], "main_title": (main["commit"]["message"] or "").split("\n")[0][:120],
           "last_success": None, "in_progress": False}
    if not has_rel:
        prn = pending_release_pr(repo, token)
        out["pending_pr"] = prn
        out["block"] = f"Workflow not on main yet (merge PR #{prn})" if prn else "Workflow not on main yet"
        return out
    runs = gh_get(f"repos/{full(repo)}/actions/workflows/play-release.yml/runs?per_page=10", token).get("workflow_runs", [])
    runs = [x for x in runs if not is_test_build(x)]
    out["in_progress"] = any(x["status"] != "completed" for x in runs)
    for x in runs:
        if x["status"] == "completed" and x["conclusion"] == "success":
            info = release_info(repo, x, token)
            out["last_success"] = {**info, "id": x["id"], "commit": info.get("commit") or x["head_sha"]}
            break
    if out["in_progress"]:
        out["block"] = "A release is building right now"
    elif out["last_success"] and out["last_success"]["commit"] and main["sha"].startswith(out["last_success"]["commit"][:7]):
        ls = out["last_success"]
        out["block"] = f"Already published: versionCode {ls.get('version_code') or '?'} (commit {ls['commit'][:7]})"
    else:
        out["block"] = None
    if not runs:
        return out
    r = runs[0]
    info = release_info(repo, r, token) if r["status"] == "completed" else {"version_code": None, "tester_link": None}
    out["run"] = {"id": r["id"], "status": r["status"], "conclusion": r["conclusion"], "url": r["html_url"],
                  "created_at": r["created_at"], "updated_at": r["updated_at"],
                  "head": (r.get("head_commit") or {}).get("message", "").split("\n")[0][:120], **info}
    return out


def mask_secrets(text):
    """Hide anything that looks like a key, token or password in a log line before it reaches the page."""
    import re
    t = re.sub(r"-----BEGIN [A-Z ]+-----.*", "••••", text)
    t = re.sub(r"\b(gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|AIza[0-9A-Za-z_-]{20,}|ya29\.[0-9A-Za-z_.-]+|sk-[A-Za-z0-9_-]{16,})", "••••", t)
    t = re.sub(r"(?i)\b(password|passwd|secret|token|api[_-]?key|private[_-]?key|authorization|bearer)\b(\s*[:=]\s*|\s+)(?![A-Z_]{3,}\b)\S+", r"\1\2••••", t)
    t = re.sub(r"\b[A-Za-z0-9+/=_-]{32,}\b", lambda m: m.group(0) if re.fullmatch(r"[A-Z0-9_]+", m.group(0)) else "••••", t)
    return t


def first_error_line(txt):
    """First meaningful ::error:: line of a run log (GitHub prints them as ##[error]), secrets masked."""
    import re
    for line in txt.splitlines():
        m = re.search(r"##\[error\](.*)", line)
        if not m:
            continue
        msg = m.group(1).strip()
        if not msg or re.match(r"Process completed with exit code \d+\.?$", msg):
            continue
        return mask_secrets(msg)[:240]
    return None


PLAY_APPS = {  # package and Internal testing link per app (fixed in Play Console)
    "little-kitchen": ("com.maniatramco.littlekitchen", "https://play.google.com/apps/internaltest/4699449936734206003"),
    "muddy-paws-spa": ("com.maniatramco.muddypaws", "https://play.google.com/apps/internaltest/4701586315103519279"),
    "Book": ("com.maniatramco.bookreader", "https://play.google.com/apps/internaltest/4700369064707474650"),
    "Lapi": ("com.maniatramco.lapi", "https://play.google.com/apps/internaltest/4701458884337905330"),
    "workshop-agent": ("com.maniatramco.workshopagent", "https://play.google.com/apps/internaltest/4700578012885564767"),
    "agents-workshop": ("com.maniatramco.agentsworkshop", "https://play.google.com/apps/internaltest/4701722577759468243"),
}


def with_play_links(repo, info):
    """Every release shows the Internal tester link (works now), the Closed testing link and the Store page,
    also for runs from before the workflows printed closed_url / store_url."""
    if repo not in PLAY_APPS or not info or not info.get("version_code"):
        return info
    pkg, internal = PLAY_APPS[repo]
    out = dict(info)
    link = out.get("tester_link") or ""
    if "/apps/testing/" in link and not out.get("closed_url"):
        out["closed_url"] = link
    if not link or "/apps/testing/" in link:
        out["tester_link"] = internal
    if not out.get("closed_url") and (out.get("track") or "") in ("alpha", "beta", "internal,alpha"):
        out["closed_url"] = f"https://play.google.com/apps/testing/{pkg}"
    out.setdefault("store_url", None)
    out["store_url"] = out["store_url"] or f"https://play.google.com/store/apps/details?id={pkg}"
    return out


def release_info(repo, r, token):
    """versionCode / versionName / track / tester_url / commit printed by the release workflow (parsed once per run)."""
    import re
    if r["id"] not in _release_info:
        info = {"version_code": None, "tester_link": None}
        if True:
            try:
                jobs = gh_get(f"repos/{full(repo)}/actions/runs/{r['id']}/jobs", token).get("jobs", [])
                txt = "\n".join(gh_job_log(repo, j["id"], token) for j in jobs[:2])
                def key(k, pat=r"(\S+)"):
                    # the workflow prints plain lines like "versionCode=1003"; skip the echo of the command itself
                    vals = [v for v in re.findall(r"(?:^|\s)" + k + r"=" + pat, txt, re.M) if "$" not in v and "{" not in v]
                    return vals[-1].strip().strip('"\'') if vals else None
                vc = key("versionCode", r"(\d{1,9})")
                if not vc:
                    old = re.findall(r"version_?code\D{0,12}(\d{1,9})", txt, re.I)
                    vc = old[-1] if old else None
                link = key("tester_url", r"(https://\S+)")
                if not link:
                    old = re.findall(r"https://play\.google\.com/apps/(?:internaltest|testing)/[\w./?=&-]+", txt)
                    link = old[-1] if old else None
                _release_info[r["id"]] = {"version_code": vc, "tester_link": link,
                                          "version_name": key("versionName"), "track": key("track", r"([A-Za-z_-]+)"),
                                          "commit": key("commit", r"([0-9a-f]{7,40})"),
                                          "closed_url": key("closed_url", r"(https://\S+)"),
                                          "store_url": key("store_url", r"(https://\S+)"),
                                          "review": key("review", r"(sent|saved-not-sent)"),
                                          "error": first_error_line(txt) if r.get("conclusion") not in (None, "success") else None,
                                          "failed_step": next((st["name"] for j in jobs for st in j.get("steps", [])
                                                               if st.get("conclusion") == "failure"), None)}
            except Exception:  # noqa: BLE001
                return info   # a failed download is not cached: the next refresh tries again
    return with_play_links(repo, _release_info[r["id"]])


_history = {"at": 0.0, "data": None}


def _history_run(repo, r, kind, token):
    """One row of the App history: a Publish or Promote run with what it released."""
    from datetime import datetime
    info = release_info(repo, r, token) if r["status"] == "completed" else {}
    secs = None
    try:
        if r["status"] == "completed" and r.get("run_started_at"):
            t = lambda v: datetime.fromisoformat(v.replace("Z", "+00:00"))  # noqa: E731
            secs = max(0, int((t(r["updated_at"]) - t(r["run_started_at"])).total_seconds()))
    except Exception:  # noqa: BLE001
        pass
    return {"id": r["id"], "kind": kind, "number": r.get("run_number"), "status": r["status"], "conclusion": r["conclusion"],
            "url": r["html_url"], "created_at": r["created_at"], "updated_at": r["updated_at"], "seconds": secs,
            "by": (r.get("triggering_actor") or r.get("actor") or {}).get("login"),
            "head": (r.get("head_commit") or {}).get("message", "").split("\n")[0][:120],
            "version_code": info.get("version_code"), "version_name": info.get("version_name"), "track": info.get("track"),
            "commit": info.get("commit") or r["head_sha"], "review": info.get("review"),
            "tester_link": info.get("tester_link"), "closed_url": info.get("closed_url"), "store_url": info.get("store_url"),
            "error": info.get("error"), "failed_step": info.get("failed_step")}


def app_history_one(repo, token):
    """Everything the App history screen shows for one app. A failure is reported as an error, never filled in."""
    try:
        summ = release_summary(repo, token)
        if not summ:
            return None
        base = f"repos/{full(repo)}/actions/workflows"
        runs = []
        if summ["on_main"]:
            rel = gh_get(f"{base}/play-release.yml/runs?per_page=15", token).get("workflow_runs", [])
            runs += [_history_run(repo, r, "publish", token) for r in rel if not is_test_build(r)]
            if summ["has_promote"]:
                pro = gh_get(f"{base}/play-promote.yml/runs?per_page=10", token).get("workflow_runs", [])
                runs += [_history_run(repo, r, "promote", token) for r in pro]
        runs.sort(key=lambda x: x["created_at"], reverse=True)
        current = next((x for x in runs if x["kind"] == "publish" and x["conclusion"] == "success"), None)
        nxt = {"available": False, "ahead": None, "commits": [], "compare_url": None, "first": current is None}
        if not summ["on_main"]:
            pass
        elif not current:
            nxt["available"] = True      # never published: the first release builds main
        elif not summ["main_sha"].startswith((current.get("commit") or "?")[:7]):
            nxt["available"] = True
            try:
                cmp = gh_get(f"repos/{full(repo)}/compare/{current['commit']}...{summ['main_sha']}", token)
                nxt.update(ahead=cmp.get("ahead_by"), compare_url=cmp.get("html_url"), available=cmp.get("ahead_by", 1) > 0,
                           commits=[{"sha": c["sha"], "title": (c["commit"]["message"] or "").split("\n")[0][:120],
                                     "at": (c["commit"].get("committer") or {}).get("date")}
                                    for c in cmp.get("commits", [])[-8:]][::-1])
            except Exception:  # noqa: BLE001
                pass             # the count is unknown; main still differs from the released commit
        pkg = PLAY_APPS.get(repo, (None, None))[0]
        try:
            deploy = deploy_summary(repo, token, summ["main_sha"], (current or {}).get("commit"))
        except Exception as e:  # noqa: BLE001
            deploy = {"set_up": False, "error": mask_secrets(str(e))[:240]}
        try:
            place = choose_place(repo, token, "publish", busy=_gh_busy())
            where = place["mode"]
        except Exception:  # noqa: BLE001
            place, where = None, None       # unknown: the page shows no switch rather than a guess
        return {"repo": repo, "github": full(repo), "package": pkg, "on_main": summ["on_main"], "has_promote": summ["has_promote"],
                "block": summ.get("block"), "in_progress": summ["in_progress"], "main_sha": summ["main_sha"],
                "main_title": summ["main_title"], "current": current, "next": nxt, "runs": runs, "deploy": deploy,
                "build_on": where, "place": place}
    except Exception as e:  # noqa: BLE001
        return {"repo": repo, "error": mask_secrets(str(e))[:240]}


# ---------------------------------------------------------------- Deploy (live content, no Play release)
# An app opts in with two files on main: .workshop/deploy.json and .github/workflows/live-deploy.yml.
# deploy.json: {"live": "where Deploy puts it, in plain words",
#               "native": ["regexes of files that change the phone app itself (they need a Play release)"]}
# live-deploy.yml runs on GitHub's machines (or the app's own server), so Deploy works while the PC is off.
DEPLOY_WF = "live-deploy.yml"
DEPLOY_CFG = ".workshop/deploy.json"


def deploy_cfg(repo, token):
    """The app's deploy.json from main, or None when the app has no Deploy."""
    import base64
    try:
        f = gh_get(f"repos/{full(repo)}/contents/{DEPLOY_CFG}?ref=main", token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    cfg = json.loads(base64.b64decode(f.get("content") or "").decode("utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"{DEPLOY_CFG} is not a JSON object")
    native = cfg.get("native") or []
    if not isinstance(native, list) or not all(isinstance(x, str) for x in native):
        raise ValueError(f"{DEPLOY_CFG}: native must be a list of patterns")
    return {"live": str(cfg.get("live") or "")[:200], "native": native}


def native_changes(patterns, files):
    """Changed files that alter the phone app itself, so they reach phones only through a Play release."""
    import re
    out = []
    for f in files:
        name = f.get("filename") or ""
        for p in patterns:
            try:
                if re.search(p, name):
                    out.append(name)
                    break
            except re.error:
                continue
    return out


def deploy_summary(repo, token, main_sha, play_commit):
    """What is live for an app, whether main is newer, and whether main also needs a Play release."""
    cfg = deploy_cfg(repo, token)
    if cfg is None:
        return {"set_up": False}
    if not on_main(repo, f".github/workflows/{DEPLOY_WF}", token):
        return {"set_up": False, "live": cfg["live"], "block": f"{DEPLOY_WF} is not on main yet"}
    runs = gh_get(f"repos/{full(repo)}/actions/workflows/{DEPLOY_WF}/runs?per_page=10", token).get("workflow_runs", [])
    in_progress = any(x["status"] != "completed" for x in runs)
    ok = next((x for x in runs if x["status"] == "completed" and x["conclusion"] == "success"), None)
    current = None
    if ok:
        current = {"id": ok["id"], "commit": ok["head_sha"], "at": ok["updated_at"], "url": ok["html_url"],
                   "title": (ok.get("head_commit") or {}).get("message", "").split("\n")[0][:120],
                   "by": (ok.get("triggering_actor") or ok.get("actor") or {}).get("login")}
    out = {"set_up": True, "live": cfg["live"], "in_progress": in_progress, "current": current,
           "ahead": None, "commits": [], "needs_play": [], "block": None,
           "runs": [{"id": x["id"], "status": x["status"], "conclusion": x["conclusion"], "url": x["html_url"],
                     "created_at": x["created_at"], "commit": x["head_sha"],
                     "by": (x.get("triggering_actor") or x.get("actor") or {}).get("login")} for x in runs[:5]]}
    if current and current["commit"] == main_sha:
        out["ahead"] = 0
    elif current:
        cmp = gh_get(f"repos/{full(repo)}/compare/{current['commit']}...{main_sha}", token)
        out["ahead"] = cmp.get("ahead_by")
        out["commits"] = [{"sha": c["sha"], "title": (c["commit"]["message"] or "").split("\n")[0][:120]}
                          for c in cmp.get("commits", [])[-8:]][::-1]
    # the phone app on Play: does main change it since the last Play release? Then Deploy alone is not enough.
    if play_commit and not main_sha.startswith(play_commit[:7]) and cfg["native"]:
        cmp = gh_get(f"repos/{full(repo)}/compare/{play_commit}...{main_sha}", token)
        out["needs_play"] = native_changes(cfg["native"], cmp.get("files", []))[:20]
    if in_progress:
        out["block"] = "A deploy is running right now"
    elif out["ahead"] == 0:
        out["block"] = f"Main ({main_sha[:7]}) is already live"
    return out


BUILD_VAR = "BUILD_ON"     # repo variable the workflows read: "pc" = Mani's PC runner, anything else = GitHub's machines
MODE_VAR = "BUILD_MODE"    # Mani's choice in App history: "auto" (the coordinator decides), "github" or "pc"
MODES = ("auto", "github", "pc")
LONG_BUILD_S = 10 * 60     # a build that takes longer than this on GitHub's machines goes to the PC when it is on
GH_BUSY_S = 3 * 60         # GitHub is "busy" when a job has waited this long for one of its machines


def repo_var(repo, name, token):
    try:
        return (gh_get(f"repos/{full(repo)}/actions/variables/{name}", token).get("value") or "").strip().lower()
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return None


def set_repo_var(repo, name, value, token):
    base = f"repos/{full(repo)}/actions/variables"
    code, res = gh_send("PATCH", f"{base}/{name}", token, {"name": name, "value": value})
    if code == 404:
        code, res = gh_send("POST", base, token, {"name": name, "value": value})
    return code, res


def build_mode(repo, token):
    """Mani's choice: "auto" (default), "github" or "pc". Before BUILD_MODE existed, BUILD_ON=pc meant "pc"."""
    m = repo_var(repo, MODE_VAR, token)
    if m in MODES:
        return m
    return "pc" if repo_var(repo, BUILD_VAR, token) == "pc" else "auto"


def build_on(repo, token):
    """Where this app's release workflows run next: "github" or "pc" (the BUILD_ON variable)."""
    return "pc" if repo_var(repo, BUILD_VAR, token) == "pc" else "github"


def _median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def build_times(repo, token):
    """Typical Play build time in seconds on GitHub's machines and on the PC, from the last finished builds
    (test builds count: they build the same bundle). Job time only, without waiting for a machine."""
    runs = gh_get(f"repos/{full(repo)}/actions/workflows/play-release.yml/runs?per_page=12", token).get("workflow_runs", [])
    took = {"github": [], "pc": []}
    for r in [r for r in runs if r["status"] == "completed" and r["conclusion"] == "success"][:8]:
        for j in run_jobs(repo, r, token):
            if j.get("started_at") and j.get("completed_at"):
                s = (parse_time(j["completed_at"]) - parse_time(j["started_at"])).total_seconds()
                took["github" if on_github(j.get("runner")) else "pc"].append(s)
    return {k: _median(v) for k, v in took.items()}


def pc_online(repo, token):
    """Is one of the PC's runners for this repo online (it can take a build now)?"""
    try:
        rn = gh_get(f"repos/{full(repo)}/actions/runners", token).get("runners", [])
    except Exception:  # noqa: BLE001
        return False
    return any(r["status"] == "online" for r in rn)


def github_busy(token, now=None):
    """Seconds the longest job has waited for one of GitHub's machines across the apps (0 = none waiting)."""
    now = now or datetime.now(timezone.utc)
    longest = 0
    for repo in release_repos():
        try:
            runs = gh_get(f"repos/{full(repo)}/actions/runs?status=queued&per_page=10", token).get("workflow_runs", [])
        except Exception:  # noqa: BLE001
            continue
        for r in runs:
            waited = (now - parse_time(r["created_at"])).total_seconds()
            if waited < GH_BUSY_S:
                continue
            jobs = run_jobs(repo, r, token)
            if any(not j.get("runner") and not any(l in ("self-hosted", "mani-pc") for l in j.get("labels", [])) for j in jobs):
                longest = max(longest, waited)
    return longest


def mins(s):
    return f"about {max(1, round(s / 60))} min" if s else "unknown"


def choose_place(repo, token, what="publish", busy=None):
    """The coordinator's choice for the next build: {where, mode, reason, alert, github_s, pc_s, pc_online}.
    Short builds run on GitHub's machines. Long ones (over LONG_BUILD_S on GitHub) or any build while GitHub is
    busy go to the PC if its runners are on; if they are off, GitHub builds it and the page asks to switch them on."""
    mode = build_mode(repo, token)
    online = pc_online(repo, token)
    times = build_times(repo, token) if what == "publish" else {"github": None, "pc": None}
    out = {"mode": mode, "pc_online": online, "github_s": times["github"], "pc_s": times["pc"], "alert": None}
    if mode == "github":
        return {**out, "where": "github", "reason": "You chose GitHub for this app."}
    if mode == "pc":
        return {**out, "where": "pc", "reason": "You chose your PC for this app.",
                "alert": None if online else "Your PC's runners are off: the build waits until you switch them on (Start runners)."}
    if what != "publish":
        return {**out, "where": "github", "reason": "Promote only moves a release on Google Play: quick on GitHub."}
    busy = github_busy(token) if busy is None else busy
    long_ = (times["github"] or 0) > LONG_BUILD_S
    if not long_ and not busy:
        return {**out, "where": "github", "reason": f"Short build ({mins(times['github'])} on GitHub's machines)."
                if times["github"] else "No build time known yet: GitHub's machines first."}
    why = (f"GitHub's machines are busy (a job has waited {mins(busy)})" if busy
           else f"This build takes {mins(times['github'])} on GitHub's machines")
    if online:
        return {**out, "where": "pc", "reason": why + ", so your PC builds it" + (f" ({mins(times['pc'])} there)" if times["pc"] else "")
                + (" and GitHub's free minutes stay for short builds." if not busy else ".")}
    return {**out, "where": "github", "reason": why + ", and your PC's runners are off, so GitHub builds it.",
            "alert": "Switch on your PC's runners (Start runners) to make builds like this faster."}


def set_build_on(body, token):
    """Mani's choice for an app: auto, GitHub or PC. Only called after Mani confirmed in the page."""
    repo, mode = body.get("repo"), body.get("where")
    if repo not in release_repos():
        return 400, {"message": "unknown app"}
    if mode not in MODES:
        return 400, {"message": "Pick Auto, GitHub or PC."}
    code, res = set_repo_var(repo, MODE_VAR, mode, token)
    if code in (201, 204) and mode != "auto":
        code, res = set_repo_var(repo, BUILD_VAR, mode, token)
    if code in (201, 204):
        _history["at"] = 0.0
        return 200, {"message": f"{repo}: " + {"auto": "the coordinator picks GitHub or your PC for each build.",
                                                  "github": "builds on GitHub's machines.", "pc": "builds on your PC."}[mode]}
    return code, {"message": "GitHub refused: " + str(res.get("message"))}


def place_build(repo, token, what):
    """Set BUILD_ON for the build about to start, as the coordinator chose. Returns the choice."""
    choice = choose_place(repo, token, what)
    if build_on(repo, token) != choice["where"]:
        code, res = set_repo_var(repo, BUILD_VAR, choice["where"], token)
        if code not in (201, 204):
            raise RuntimeError("GitHub refused to set BUILD_ON: " + str(res.get("message")))
    return choice


def dispatch_deploy(body, token):
    """Deploy main live (live-deploy.yml). Only called after Mani confirmed in the page."""
    repo = body.get("repo")
    if repo not in release_repos():
        return 400, {"message": "unknown app"}
    main_sha = gh_get(f"repos/{full(repo)}/commits/main", token)["sha"]
    ds = deploy_summary(repo, token, main_sha, None)
    if not ds.get("set_up"):
        return 409, {"message": ds.get("block") or f"Deploy is not set up for {repo}."}
    if ds.get("block"):
        return 409, {"message": ds["block"]}
    code, res = gh_send("POST", f"repos/{full(repo)}/actions/workflows/{DEPLOY_WF}/dispatches", token, {"ref": "main"})
    if code == 204:
        _history["at"] = 0.0
        return 200, {"message": f"Deploying {repo} ({main_sha[:7]}). Watch it on the Live page."}
    return code, {"message": "GitHub refused: " + str(res.get("message"))}


_busy = {"at": 0.0, "s": 0}


def _gh_busy():
    """github_busy, read at most once a minute (App history asks for every app)."""
    if time.time() - _busy["at"] > 60:
        _busy.update(at=time.time(), s=github_busy(token_cached()))
    return _busy["s"]


def app_history(fresh=False):
    """App-wise release history for the App history screen (kept for a minute; fresh=True reads GitHub again)."""
    if not fresh and _history["data"] and time.time() - _history["at"] < 60:
        return _history["data"]
    token = token_cached()
    apps = [a for a in pool.map(lambda r: app_history_one(r, token), release_repos()) if a]
    data = {"apps": apps, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    _history.update(at=time.time(), data=data)
    return data


def dispatch_release(body, token):
    """Publish (play-release.yml) or promote (play-promote.yml). Only called after Mani confirmed in the page."""
    repo, action = body.get("repo"), body.get("action")
    if repo not in release_repos():
        return 400, {"message": "unknown app"}
    if action == "publish":
        track = body.get("track")
        if track not in ("internal", "alpha"):
            return 400, {"message": "Pick Internal or Alpha."}
        rs = release_summary(repo, token)
        if not rs or not rs.get("on_main"):
            return 409, {"message": (rs or {}).get("block") or "Workflow not on main yet."}
        if rs.get("block"):
            return 409, {"message": rs["block"]}
        choice = place_build(repo, token, "publish")
        code, res = gh_send("POST", f"repos/{full(repo)}/actions/workflows/play-release.yml/dispatches", token,
                            {"ref": "main", "inputs": {"track": track}})
        if code == 404:
            return 409, {"message": "Workflow not on main yet."}
        where = "your PC" if choice["where"] == "pc" else "GitHub's machines"
        msg = f"Publishing {repo} to {track} on {where}. {choice['reason']}" + (f" {choice['alert']}" if choice.get("alert") else "")
        return (200, {"message": msg, "alert": choice.get("alert")}) if code == 204 \
            else (code, {"message": "GitHub refused: " + str(res.get("message"))})
    if action == "promote":
        frm, to, vc = body.get("from"), body.get("to"), str(body.get("version_code") or "")
        if frm not in ("internal", "alpha") or to not in ("alpha", "production") or frm == to:
            return 400, {"message": "Pick where to promote from and to."}
        if to == "production" and body.get("confirm_name") != repo:
            return 400, {"message": f"Type {repo} to confirm a production release."}
        if not on_main(repo, ".github/workflows/play-promote.yml", token):
            return 409, {"message": "Promote workflow not on main yet."}
        inputs = {"from": frm, "to": to}
        place_build(repo, token, "promote")
        if vc.isdigit():
            inputs["version_code"] = vc
        code, res = gh_send("POST", f"repos/{full(repo)}/actions/workflows/play-promote.yml/dispatches", token,
                            {"ref": "main", "inputs": inputs})
        return (200, {"message": f"Promoting {repo} from {frm} to {to}."}) if code == 204 \
            else (code, {"message": "GitHub refused: " + str(res.get("message"))})
    return 400, {"message": "unknown action"}


# ---------------------------------------------------------------- Claude session details (from the job log)
def _tool_summary(name, inp):
    inp = inp or {}
    for k in ("file_path", "path", "notebook_path"):
        if inp.get(k):
            p = str(inp[k]); return p.split("/_work/")[-1].split("/", 2)[-1] if "/_work/" in p else p
    if name == "Bash":
        return (inp.get("description") + ": " if inp.get("description") else "") + str(inp.get("command", ""))[:160]
    if name in ("Grep", "Glob"):
        return str(inp.get("pattern", ""))[:120]
    if name == "TodoWrite":
        todos = inp.get("todos") or []
        return f"{sum(1 for t in todos if t.get('status') == 'completed')}/{len(todos)} done"
    if name == "WebFetch":
        return str(inp.get("url", ""))[:120]
    return ", ".join(f"{k}={str(v)[:40]}" for k, v in list(inp.items())[:2])


def parse_claude_session(lines):
    """Rebuild a Claude Code session from show_full_output (pretty-printed stream-json) log lines."""
    import re
    ts_re = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z ?(.*)$")
    objs, cur, cur_ts = [], None, None
    max_turns = None
    for raw in lines:
        m = ts_re.match(raw)
        ts, body = (m.group(1) + "Z", m.group(2)) if m else (None, raw)
        mt = re.search(r"--max-turns[ =](\d+)", body)
        if mt:
            max_turns = int(mt.group(1))
        if cur is None:
            if body == "{":
                cur, cur_ts = [body], ts
        else:
            cur.append(body)
            if body == "}":
                try:
                    o = json.loads("\n".join(cur)); o["_ts"] = cur_ts; objs.append(o)
                except Exception:  # noqa: BLE001
                    pass
                cur = None
    s = {"found": bool(objs), "model": None, "session_id": None, "started_at": None, "timeline": [], "messages": [],
         "files": [], "turns": 0, "max_turns": max_turns, "result": None, "todos": None}
    pending = {}
    for o in objs:
        t = o.get("type")
        if t == "system" and o.get("subtype") == "init":
            s["model"] = o.get("model") or s["model"]; s["session_id"] = o.get("session_id"); s["started_at"] = s["started_at"] or o["_ts"]
        elif t == "assistant":
            s["turns"] += 1
            msg = o.get("message") or {}
            s["model"] = msg.get("model") or s["model"]
            for c in msg.get("content") or []:
                if c.get("type") == "text" and c.get("text", "").strip():
                    s["messages"].append({"at": o["_ts"], "text": c["text"].strip()[:4000]})
                    s["timeline"].append({"at": o["_ts"], "kind": "text", "label": "Wrote", "detail": c["text"].strip()[:160]})
                elif c.get("type") == "thinking":
                    s["timeline"].append({"at": o["_ts"], "kind": "think", "label": "Thinking", "detail": ""})
                elif c.get("type") == "tool_use":
                    name, inp = c.get("name", "?"), c.get("input") or {}
                    item = {"at": o["_ts"], "kind": "tool", "label": name, "detail": _tool_summary(name, inp), "status": "running"}
                    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
                        f = _tool_summary(name, inp)
                        if f and f not in s["files"]:
                            s["files"].append(f)
                    if name == "TodoWrite":
                        s["todos"] = [{"text": x.get("content") or x.get("activeForm"), "status": x.get("status")} for x in inp.get("todos") or []]
                    pending[c.get("id")] = item
                    s["timeline"].append(item)
        elif t == "user":
            for c in (o.get("message") or {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in pending:
                    pending[c["tool_use_id"]]["status"] = "error" if c.get("is_error") else "done"
        elif t == "result":
            usage = o.get("usage") or {}
            s["result"] = {"text": (o.get("result") or "")[:6000], "turns": o.get("num_turns"), "duration_ms": o.get("duration_ms"),
                           "cost_usd": o.get("total_cost_usd"), "is_error": o.get("is_error"), "subtype": o.get("subtype"),
                           "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                           "cache_read": usage.get("cache_read_input_tokens"),
                           "models": {k: {"in": v.get("inputTokens"), "out": v.get("outputTokens"), "cost": v.get("costUSD")}
                                      for k, v in (o.get("modelUsage") or o.get("model_usage_since_last_result") or {}).items()}}
    s["timeline"] = s["timeline"][-300:]
    s["messages"] = s["messages"][-12:]
    return s


def claude_session(repo, run_id):
    token = token_cached()
    if repo not in REPOS:
        return {"error": "unknown repo"}
    r = gh_get(f"repos/{full(repo)}/actions/runs/{int(run_id)}", token)
    jobs = gh_get(f"repos/{full(repo)}/actions/runs/{int(run_id)}/jobs?per_page=20", token).get("jobs", [])
    # plan-first workflows start with a short "route" job: show the Claude job (plan/build), not the router
    work = [j for j in jobs if j["name"] not in ("route",) and j.get("conclusion") != "skipped"] or jobs
    job = next((j for j in work if j["status"] == "in_progress"), None) or (work[-1] if work else None)
    base = {"repo": repo, "run_id": int(run_id), "workflow": r["name"], "title": r.get("display_title"), "status": r["status"],
            "conclusion": r["conclusion"], "url": r["html_url"], "runner": job and job.get("runner_name"),
            "job_started_at": job and job.get("started_at"), "job_completed_at": job and job.get("completed_at"),
            "step": next((st["name"] for st in (job or {}).get("steps", []) if st["status"] == "in_progress"), None)}
    link = None
    for x in (state["snapshot"] or {}).get("runs", []):
        if x.get("id") == int(run_id):
            link = x.get("link")
    base["link"] = link
    if not job:
        return {**base, "source": "none", "session": parse_claude_session([])}
    if job["status"] == "in_progress" and (job.get("runner_name") or "").startswith("mani-pc-"):
        lines = runner_log(job["runner_name"], 60000).get("lines", [])
        return {**base, "source": "live", "session": parse_claude_session(lines)}
    if job["status"] == "completed":
        key = ("joblog-full", job["id"])
        if key not in job_cache:
            try:
                job_cache[key] = gh_job_log(repo, job["id"], token).splitlines()
            except Exception:  # noqa: BLE001
                job_cache[key] = []
        sess = parse_claude_session(job_cache[key])
        if not sess["files"] and link:
            # Claude often edits with shell commands; take the file list from its pull request instead
            try:
                if link.get("kind") == "PR":
                    prn = link["number"]
                else:
                    prs = gh_get(f"repos/{full(repo)}/pulls?state=all&head={OWNER}:claude/issue-{link['number']}", token)
                    prn = prs[0]["number"] if prs else None
                if prn:
                    files = gh_get(f"repos/{full(repo)}/pulls/{prn}/files?per_page=100", token)
                    sess["files"] = [f["filename"] for f in files if "pr-screenshots" not in f["filename"]][:40]
                    sess["files_from_pr"] = prn
            except Exception:  # noqa: BLE001
                pass
        return {**base, "source": "stored", "session": sess}
    return {**base, "source": "waiting", "session": parse_claude_session([])}


# ---------------------------------------------------------------- dashboard versions (switchable, all on the same live data)
VERSIONS_DIR = os.path.join(HERE, "versions")
CURRENT_META = {"id": "current", "name": "Current", "date": None,
                "desc": "Latest design: live lanes first, review list, compact KPI row, releases."}


def list_versions():
    out = [dict(CURRENT_META, date=datetime.fromtimestamp(os.path.getmtime(os.path.join(HERE, "index.html"))).strftime("%Y-%m-%d %H:%M"))]
    if os.path.isdir(VERSIONS_DIR):
        for name in sorted(os.listdir(VERSIONS_DIR), reverse=True):
            meta = load_json(os.path.join(VERSIONS_DIR, name, "meta.json"), None)
            if meta and os.path.exists(os.path.join(VERSIONS_DIR, name, "index.html")):
                out.append(meta)
    return out


def version_file(vid):
    if vid in (None, "", "current"):
        return os.path.join(HERE, "index.html")
    if not all(c.isalnum() or c in "-_" for c in vid):
        return None
    f = os.path.join(VERSIONS_DIR, vid, "index.html")
    return f if os.path.exists(f) else None


SWITCHER = r"""
<div id="__vs" style="position:fixed;left:12px;bottom:12px;z-index:9999;font:13px 'Segoe UI',system-ui,sans-serif">
  <button id="__vsBtn" title="Switch dashboard version" style="display:flex;align-items:center;gap:6px;height:30px;padding:0 12px;border-radius:999px;border:1px solid rgba(128,128,128,.4);background:rgba(255,255,255,.92);color:#172033;cursor:pointer;box-shadow:0 4px 14px rgba(0,0,0,.15);font:inherit;font-weight:600">&#x21C4; <span id="__vsName">Version</span></button>
  <div id="__vsMenu" style="display:none;position:absolute;left:0;bottom:38px;width:320px;max-width:86vw;background:#fff;color:#172033;border:1px solid #cdd3e2;border-radius:12px;box-shadow:0 16px 40px rgba(0,0,0,.25);padding:6px"></div>
</div>
<script>
(function () {
  const btn = document.getElementById('__vsBtn'), menu = document.getElementById('__vsMenu');
  if (matchMedia('(max-width: 700px)').matches) document.getElementById('__vs').style.bottom = '74px';
  async function loadV() {
    const d = await (await fetch('/api/versions', {cache: 'no-store'})).json();
    const cur = d.versions.find(v => v.id === d.selected) || d.versions[0];
    document.getElementById('__vsName').textContent = 'Version: ' + cur.name;
    menu.innerHTML = '<div style="padding:6px 10px;font-weight:700">Dashboard version</div>' + d.versions.map(v =>
      `<button data-v="${v.id}" style="display:block;width:100%;text-align:left;border:0;background:${v.id === d.selected ? '#E6EEFF' : 'transparent'};padding:8px 10px;border-radius:8px;cursor:pointer;color:inherit;font:inherit">
        <b>${v.name}</b>${v.id === d.selected ? ' &#10003;' : ''}<span style="float:right;color:#5B6478;font-size:12px">${v.date || ''}</span>
        <div style="color:#5B6478;font-size:12px;margin-top:2px">${v.desc || ''}</div></button>`).join('');
  }
  window.__openVersions = () => { menu.style.display = 'block'; loadV(); };
  btn.onclick = (e) => { e.stopPropagation(); if (menu.style.display === 'block') menu.style.display = 'none'; else window.__openVersions(); };
  document.addEventListener('click', (e) => { if (!e.target.closest('#__vs')) menu.style.display = 'none'; });
  menu.onclick = async (e) => {
    const b = e.target.closest('[data-v]'); if (!b) return;
    await fetch('/api/ui-version', {method: 'POST', headers: {'X-Dashboard': '1', 'Content-Type': 'application/json'}, body: JSON.stringify({id: b.dataset.v})});
    location.href = '/';
  };
  loadV();
})();
</script>
"""


def serve_version_html(vid):
    f = version_file(vid)
    if not f:
        return None
    with open(f, "rb") as fh:
        html = fh.read().decode("utf-8")
    i = html.rfind("</body>")
    html = (html[:i] + SWITCHER + html[i:]) if i >= 0 else html + SWITCHER
    return html.encode("utf-8")


# ---------------------------------------------------------------- live log
LOG_SCRIPT = r'''
cd "/home/runner/actions-runners/$1/_diag" 2>/dev/null || { echo "##SOURCE none"; exit 0; }
pages=$(ls -tr pages/*.log 2>/dev/null)
if [ -n "$pages" ]; then
  echo "##SOURCE live"
  cat $pages | tail -n "$2"
else
  w=$(ls -t Worker_*.log 2>/dev/null | head -1)
  echo "##SOURCE last"
  echo "##FILE $w"
  [ -n "$w" ] && grep -aE "Processing step|Finishing:|Step result|Job result|Job request|Starting step|Run job|conclusion|Result:" "$w" | sed -E 's/^\[([0-9-]+ [0-9:]+)Z? ([A-Z]+) [A-Za-z.]+\] /\1  /' | tail -n "$2"
fi
'''


def runner_log(name, lines=400):
    known = {r["name"] for r in (state["snapshot"] or {}).get("runners", [])}
    if name not in known or not name.startswith("mani-pc-"):
        return {"error": "unknown runner"}
    if not wsl_running():
        return {"source": "off", "lines": [], "note": "WSL is not running."}
    folder = name[len("mani-pc-"):]
    code, out = run(["wsl.exe", "-d", DISTRO, "--exec", "bash", "-c", LOG_SCRIPT, "log", folder, str(int(lines))],
                    timeout=20)
    src, file_, body = "none", None, []
    for line in out.splitlines():
        if line.startswith("##SOURCE "):
            src = line.split(" ", 1)[1].strip()
        elif line.startswith("##FILE "):
            file_ = line.split(" ", 1)[1].strip()
        else:
            body.append(line.lstrip("﻿"))
    return {"source": src, "file": file_, "lines": body}


# ---------------------------------------------------------------- start / stop
def ensure_wsl():
    """Start WSL hidden (once) and wait until it answers. Safe to call when already running."""
    if not keepalive_pids():
        subprocess.Popen(["wsl.exe", "-d", DISTRO, "--exec", "sleep", "infinity"],
                         creationflags=NO_WINDOW | DETACHED, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        if run(["wsl.exe", "-d", DISTRO, "--exec", "true"], timeout=15)[0] == 0:
            break
        time.sleep(2)


def ensure_runners():
    """Start WSL hidden (once) and the runner services. Safe to call when already running."""
    ensure_wsl()
    run(["wsl.exe", "-d", DISTRO, "-u", "root", "--exec", "systemctl", "start", "actions.runner.*"], timeout=60)
    install_queue_tool()


# one runner's systemd service; $1 = runner name, $2 = start|stop
RUNNER_UNIT_SCRIPT = (
    'for u in /etc/systemd/system/actions.runner.*."$1".service; do '
    '[ -e "$u" ] || { echo "no service for $1"; exit 3; }; systemctl "$2" "$(basename "$u")"; exit $?; done'
)


def runner_service(name, op):
    """Start or stop one runner. Starting brings Ubuntu up first if it is stopped."""
    with state_lock:
        known = {r["name"] for r in ((state.get("snapshot") or {}).get("runners") or [])}
        busy = state["action"]
    if op not in ("start", "stop") or not isinstance(name, str) or name not in known:
        return 400, {"ok": False, "message": "Pick a runner and Start or Stop."}
    if busy:
        return 409, {"ok": False, "message": "Wait: the runners are already starting or stopping."}
    if op == "stop" and not wsl_running():
        return 200, {"ok": True, "message": f"{name} is already stopped (Ubuntu is off)."}

    def work():
        try:
            if op == "start":
                ensure_wsl()
            run(["wsl.exe", "-d", DISTRO, "-u", "root", "--exec", "bash", "-c", RUNNER_UNIT_SCRIPT, "unit", name, op],
                timeout=90)
            for _ in range(20):          # GitHub takes a few seconds to show the change
                snap = build_snapshot()
                with state_lock:
                    state["snapshot"] = snap
                rn = next((r for r in snap["runners"] if r["name"] == name), None)
                if not rn or rn["status"] == ("online" if op == "start" else "offline"):
                    break
                time.sleep(3)
        finally:
            wake.set()

    threading.Thread(target=work, daemon=True).start()
    return 200, {"ok": True, "message": f"{'Starting' if op == 'start' else 'Stopping'} {name}."}


def stop_runners():
    if wsl_running():
        run(["wsl.exe", "-d", DISTRO, "-u", "root", "--exec", "systemctl", "stop", "actions.runner.*"], timeout=90)
    run(["wsl.exe", "--terminate", DISTRO], timeout=30)
    for pid in keepalive_pids():
        run(["taskkill", "/PID", str(pid), "/F"], timeout=10)


def do_action(name):
    with state_lock:
        if state["action"]:
            return False
        state.update(action=name, action_started=time.time(),
                     action_msg="Starting runners..." if name == "start" else "Stopping runners...")

    def work():
        try:
            ensure_runners() if name == "start" else stop_runners()
            # poll every 2 s until GitHub shows the expected state (max 2 min)
            want = "online" if name == "start" else "offline"
            for _ in range(60):
                snap = build_snapshot()
                with state_lock:
                    state["snapshot"] = snap
                rs = snap["runners"]
                if rs and all(r["status"] == want for r in rs):
                    break
                with state_lock:
                    state["action_msg"] = ("Waiting for GitHub to show runners online..." if name == "start"
                                           else "Waiting for GitHub to show runners offline...")
                time.sleep(2)
        finally:
            with state_lock:
                state.update(action=None, action_msg="", action_started=None)
            wake.set()

    threading.Thread(target=work, daemon=True).start()
    return True


# ---------------------------------------------------------------- refresher
def refresher():
    cpu_percent()  # prime the CPU counter
    while True:
        started = time.time()
        if not state["action"]:
            try:
                snap = build_snapshot()
                with state_lock:
                    state["snapshot"] = snap
            except Exception as e:  # noqa: BLE001
                with state_lock:
                    if state["snapshot"]:
                        state["snapshot"]["error"] = f"Refresh failed: {e}"
        wake.wait(max(2, REFRESH_SECONDS - (time.time() - started)))  # one fresh snapshot every ~12 s
        wake.clear()


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _ok_origin(self):
        host = self.headers.get("Host", "")
        return host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._ok_origin():
            return self._send(403, {"error": "forbidden"})
        if self.path in ("/", "/index.html") or self.path.startswith("/v/"):
            vid = self.path[3:].strip("/") if self.path.startswith("/v/") else settings().get("ui_version", "current")
            body = serve_version_html(vid) or serve_version_html("current")
            return self._send(200, body, "text/html; charset=utf-8")
        if self.path == "/api/versions":
            sel = settings().get("ui_version", "current")
            vs = list_versions()
            if not any(v["id"] == sel for v in vs):
                sel = "current"
            return self._send(200, {"versions": vs, "selected": sel})
        if self.path == "/api/status":
            with state_lock:
                body = {"snapshot": state["snapshot"], "action": state["action"],
                        "action_msg": state["action_msg"],
                        "action_s": int(time.time() - state["action_started"]) if state["action_started"] else None,
                        "refresh_seconds": REFRESH_SECONDS, "version": SERVER_VERSION,
                        "auto_retry": settings()["auto_retry"],
                        "settings": public_settings()}
            return self._send(200, body)
        if self.path.startswith("/api/context/"):
            from urllib.parse import parse_qs, urlparse
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                return self._send(200, context_api(u.path.rsplit("/", 1)[1], q))
            except BlockedOwner as e:
                return self._send(403, {"error": str(e), "blocked": True})
            except Exception as e:  # noqa: BLE001
                return self._send(200, {"error": str(e)})
        if self.path == "/api/settings":
            token = token_cached()
            live = {}
            for r in REPOS:
                try:
                    live[r] = repo_plan_variable(r, token)
                except Exception:  # noqa: BLE001
                    live[r] = "?"
            return self._send(200, {**public_settings(), "github": live})
        if self.path == "/api/agent":
            import agent
            return self._send(200, agent.status())
        if self.path.split("?")[0] == "/api/history":
            try:
                return self._send(200, app_history(fresh="fresh=1" in self.path))
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": mask_secrets(str(e))[:240]})
        if self.path == "/api/updates":
            import autoupdate
            return self._send(200, autoupdate.status())
        if self.path == "/api/flows":
            try:
                return self._send(200, flows())
            except Exception as e:  # noqa: BLE001
                return self._send(200, {"tasks": [], "error": str(e)})
        if self.path.startswith("/api/session?"):
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            try:
                return self._send(200, claude_session(q.get("repo", [""])[0], q.get("run", ["0"])[0]))
            except Exception as e:  # noqa: BLE001
                return self._send(200, {"error": f"Could not load the Claude session: {e}"})
        if self.path.startswith("/api/detail?"):
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            try:
                return self._send(200, detail(q.get("kind", [""])[0], q.get("repo", [""])[0], q.get("id", ["0"])[0]))
            except Exception as e:  # noqa: BLE001
                return self._send(200, {"error": f"Could not load from GitHub: {e}"})
        if self.path.startswith("/api/img?"):
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            data, ctype = proxy_image(q.get("repo", [""])[0], q.get("p", [""])[0])
            if not data:
                return self._send(404, {"error": "image not found"})
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "private, max-age=300")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith("/api/log?"):
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            return self._send(200, runner_log(q.get("runner", [""])[0]))
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        # only same-origin requests from the dashboard page (blocks other websites)
        if not self._ok_origin() or self.headers.get("X-Dashboard") != "1":
            return self._send(403, {"error": "forbidden"})
        if self.path == "/api/refresh":
            wake.set(); return self._send(200, {"ok": True})
        if self.path in ("/api/start", "/api/stop"):
            ok = do_action(self.path.rsplit("/", 1)[1])
            return self._send(200 if ok else 409, {"ok": ok})
        if self.path == "/api/ui-version":
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", "0")), 2000)) or b"{}")
            except Exception:  # noqa: BLE001
                body = {}
            vid = body.get("id") or "current"
            if vid != "current" and not version_file(vid):
                return self._send(400, {"message": "unknown version"})
            st = load_json(SETTINGS_FILE, {})
            st["ui_version"] = vid
            save_json(SETTINGS_FILE, st)
            return self._send(200, {"ok": True, "selected": vid})
        if self.path == "/api/settings":
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", "0")), 2000)) or b"{}")
            except Exception:  # noqa: BLE001
                body = {}
            st = load_json(SETTINGS_FILE, {})
            if body.get("default_model") in MODEL_LABELS:
                st["default_model"] = body["default_model"]
            before = public_settings()["plan_mode_effective"]
            if isinstance(body.get("blocked_owners"), list):
                cur = settings()["blocked_owners"]
                new = [str(x).strip() for x in body["blocked_owners"] if str(x).strip()]
                removed = [b for b in cur if b.lower() not in {n.lower() for n in new}]
                for b in removed:
                    if body.get("confirm_unblock") != b:
                        return self._send(400, {"message": f"Type {b} to unblock it."})
                st["blocked_owners"] = new
            if isinstance(body.get("watched"), list):
                st["watched"] = [w for w in body["watched"] if isinstance(w, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", w)]
            if isinstance(body.get("context"), dict):
                c = body["context"]
                st["context"] = {k: (str(c.get(k))[:100] if c.get(k) else None) for k in ("owner", "repo", "branch")}
            pm = body.get("plan_mode")
            if isinstance(pm, dict):
                g = pm.get("global") if pm.get("global") in ("on", "off") else settings()["plan_mode"]["global"]
                apps = {r: (pm.get("apps") or {}).get(r) if (pm.get("apps") or {}).get(r) in ("inherit", "on", "off") else "inherit" for r in REPOS}
                st["plan_mode"] = {"global": g, "apps": apps}
                st.pop("plan_first", None)
            save_json(SETTINGS_FILE, st)
            apply_watched()
            wake.set()
            after = public_settings()
            # Mani confirmed in the page: set the repo variable for each app whose plan mode changed
            results = {}
            token = token_cached()
            for r in REPOS:
                if after["plan_mode_effective"][r] != before[r] or (body.get("sync") and r in (body.get("sync_repos") or [])):
                    ok, msg = set_repo_plan_variable(r, after["plan_mode_effective"][r], token)
                    results[r] = {"ok": ok, "mode": after["plan_mode_effective"][r], "message": msg}
            return self._send(200, {"ok": True, "settings": after, "variables": results})
        if self.path == "/api/act":
            # JSON only: a plain HTML form on another site cannot send this
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._send(415, {"message": "JSON only"})
            try:
                length = min(int(self.headers.get("Content-Length", "0")), 100_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                code, res = act(body)
            except Exception as e:  # noqa: BLE001
                code, res = 500, {"message": f"Failed: {e}"}
            wake.set()  # refresh the dashboard right away
            return self._send(code, res)
        if self.path == "/api/ensure":
            if not keepalive_pids():
                do_action("start")
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


class ExclusiveServer(ThreadingHTTPServer):
    """Refuse to share the port, so a second launch never starts a duplicate server."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        import socket
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main():
    server = None
    if "--after-update" in sys.argv:          # the old copy is still letting go of the port
        for _ in range(30):
            try:
                server = ExclusiveServer((HOST, PORT), Handler)
                break
            except OSError:
                time.sleep(1)
    try:
        server = server or ExclusiveServer((HOST, PORT), Handler)
    except OSError:
        # already running: just make sure the runners are on, then exit
        try:
            req = urllib.request.Request(f"http://{HOST}:{PORT}/api/ensure", method="POST",
                                         headers={"X-Dashboard": "1"})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:  # noqa: BLE001
            pass
        return
    if "--no-ensure" not in sys.argv and not keepalive_pids():
        do_action("start")
    threading.Thread(target=install_queue_tool, daemon=True).start()   # heavy builds take turns through it
    threading.Thread(target=refresher, daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    threading.Thread(target=merge_queue_loop, daemon=True).start()   # Merge taps waiting for green checks
    sys.modules.setdefault("server", sys.modules[__name__])   # gate.py's "import server" must get this module, not a 2nd copy
    import gate
    gate.start()   # merge gate: checks open PRs in WSL and posts ci-ok / ai-review statuses
    import agent
    agent.start()  # Claude tasks (issue plan/build, @claude) for repos whose Claude workflows were removed
    import autoupdate
    autoupdate.start()   # keeps the Workshop Agent running, and updates it and this dashboard after a merge
    server.serve_forever()


if __name__ == "__main__":
    main()

"""Keeps Mani's PC up to date and running by itself, so nobody has to run a script on the PC.

Runs inside the PC dashboard (server.py, Windows only), every few minutes:
  1. Workshop Agent (127.0.0.1:8770): starts it hidden when it isn't answering.
  2. Workshop Agent code: when Maniatramco/workshop-agent main moved, pulls, builds into a side folder
     (the running exe stays untouched), then swaps the exe and restarts the agent. A failed build changes nothing.
  3. This dashboard: when Maniatramco/AgentDashboard main moved, downloads it, checks that it imports,
     backs up the current copy (dashboard-backup-<time>), copies app/* and pc/pc_agent.py in, restarts the
     cloud link (pc_agent.py) and itself.
Updates wait until the PC is idle: no merge-gate check, no Claude job and an empty build queue.
status() tells the dashboard and the Workshop Agent app what runs now, what main has and what's new;
update_now() checks right away (and every 30 s while the PC is busy) instead of waiting for the next 5-minute turn.
Log: autoupdate.log next to server.py.
"""
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

import server as S

HERE = S.HERE
ROOT = os.path.dirname(HERE)                                  # C:\Users\Laya\GitHubRunners
AGENT_DIR = os.path.join(ROOT, "workshop-agent")
AGENT_EXE = os.path.join(AGENT_DIR, "target", "release", "workshop-agent.exe")
AGENT_URL = "http://127.0.0.1:" + os.environ.get("WORKSHOP_AGENT_PORT", "8770") + "/"
DASH_REPO, AGENT_REPO = "Maniatramco/AgentDashboard", "Maniatramco/workshop-agent"
MARK = os.path.join(HERE, "deployed.txt")                     # AgentDashboard commit this copy came from
LOG = os.path.join(HERE, "autoupdate.log")
EVERY = 300
NO_WINDOW = getattr(S, "NO_WINDOW", 0) if os.name == "nt" else 0
DETACHED = getattr(S, "DETACHED", 0) if os.name == "nt" else 0
state = {"last": None, "dashboard": None, "agent": None, "error": None, "requested": None, "updating": None}
kick = threading.Event()              # set by update_now(): check now instead of after EVERY seconds
RETRY = 30                            # while an asked-for update waits for the PC to be idle


def log(msg):
    state["last"] = msg
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


def pythonw():
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return w if os.path.exists(w) else exe


def spawn(args, cwd, out=None):
    """Start a hidden process that outlives this one."""
    so = open(out + ".out.log", "ab") if out else subprocess.DEVNULL
    se = open(out + ".err.log", "ab") if out else subprocess.DEVNULL
    return subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=so, stderr=se,
                            creationflags=NO_WINDOW | DETACHED, close_fds=True)


def busy_reason():
    """Why an update would cut something off right now, or None when the PC is idle."""
    try:
        import gate
        if gate.state.get("current"):
            return "the merge gate is checking a pull request"
    except Exception:  # noqa: BLE001
        pass
    try:
        import agent
        if agent.state.get("current"):
            return "Claude is working on a task"
    except Exception:  # noqa: BLE001
        pass
    try:
        probe, _ = S.probe_pc()
        if probe.get("queue"):
            return "a build is in the build queue"
    except Exception:  # noqa: BLE001
        pass
    return None


def idle():
    """True when nothing would be cut off by a restart: no gate check, no Claude job, empty build queue."""
    return busy_reason() is None


def main_sha(repo, token):
    return S.gh_get(f"repos/{repo}/commits/main", token)["sha"]


# ---------------------------------------------------------------- Workshop Agent
def agent_up():
    try:
        with urllib.request.urlopen(AGENT_URL, timeout=5) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:  # noqa: BLE001
        return False


def start_agent():
    if not os.path.exists(AGENT_EXE):
        return False
    spawn([AGENT_EXE], AGENT_DIR, out=os.path.join(AGENT_DIR, "agent"))
    for _ in range(15):
        time.sleep(2)
        if agent_up():
            return True
    return False


def stop_agent():
    S.run(["taskkill", "/F", "/IM", "workshop-agent.exe"], timeout=30)


def git(args, token, timeout=300):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1",
               GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
               GIT_CONFIG_VALUE_0="Authorization: Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode())
    p = subprocess.run(["git", "-C", AGENT_DIR, *args], capture_output=True, text=True, timeout=timeout, env=env,
                       creationflags=NO_WINDOW)
    return p.returncode, (p.stdout + p.stderr).strip()


def cargo():
    c = os.path.join(os.path.expanduser("~"), ".cargo", "bin", "cargo.exe")
    return c if os.path.exists(c) else "cargo"


def agent_have(token):
    code, have = git(["rev-parse", "HEAD"], token, 30)
    return have.strip() if code == 0 else ""


def dashboard_have():
    try:
        with open(MARK, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def whats_new(repo, have, want, token):
    """First lines of the commits main has that this PC doesn't run yet (newest first, at most 10)."""
    if not have or not want or have == want:
        return []
    try:
        cmp = S.gh_get(f"repos/{repo}/compare/{have}...{want}", token)
        msgs = [c["commit"]["message"].split("\n", 1)[0] for c in cmp.get("commits", [])]
        return list(reversed(msgs))[:10]
    except Exception:  # noqa: BLE001
        return []


def recent(repo, have, token, n=5):
    """The latest commits this PC runs (newest first): short sha, ISO date, first line. Real history, for the About screen."""
    if not have:
        return []
    try:
        cs = S.gh_get(f"repos/{repo}/commits?sha={have}&per_page={n}", token)
        return [{"sha": c["sha"][:7], "date": c["commit"]["committer"]["date"],
                 "title": c["commit"]["message"].split("\n", 1)[0]} for c in cs[:n]]
    except Exception:  # noqa: BLE001
        return []


def status():
    """What the PC runs, what main has, and what an update would bring. Asks GitHub, so a few seconds at most."""
    token = S.token_cached()
    out = {"busy": busy_reason(), "requested": bool(state["requested"]), "updating": state["updating"],
           "last": state["last"], "error": state["error"], "parts": []}
    for name, repo, have in (("Workshop Agent", AGENT_REPO, agent_have(token) if token else ""),
                             ("Dashboard", DASH_REPO, dashboard_have())):
        want = ""
        if token:
            try:
                want = main_sha(repo, token)
            except Exception as e:  # noqa: BLE001
                out["error"] = f"Couldn't ask GitHub: {e}"
        out["parts"].append({"name": name, "repo": repo, "running": have[:7], "latest": want[:7],
                             "update": bool(have and want and have != want),
                             "new": whats_new(repo, have, want, token) if token else [],
                             "recent": recent(repo, have, token) if token else []})
    out["available"] = any(p["update"] for p in out["parts"])
    return out


def update_now():
    """Check and update as soon as the PC is idle, without waiting for the next 5-minute turn."""
    state["requested"] = time.time()
    kick.set()
    reason = busy_reason()
    return (f"Updating as soon as the PC is free ({reason})." if reason
            else "Checking for updates now. The app reloads by itself when it's done.")


def update_agent(token):
    """Pull, build next to the running exe, swap, restart. Returns a short result line."""
    if not os.path.isdir(os.path.join(AGENT_DIR, ".git")):
        return None
    want = main_sha(AGENT_REPO, token)
    code, have = git(["rev-parse", "HEAD"], token, 30)
    if code == 0 and have.strip() == want:
        return None
    code, out = git(["fetch", "-q", "origin", "main"], token)
    if code != 0:
        return f"agent: fetch failed: {out[-200:]}"
    code, out = git(["merge", "--ff-only", "-q", "FETCH_HEAD"], token)
    if code != 0:
        return f"agent: local changes block the update: {out[-200:]}"
    nxt = os.path.join(AGENT_DIR, "target", "next")
    p = subprocess.run([cargo(), "build", "--release", "--target-dir", nxt], cwd=AGENT_DIR, capture_output=True,
                       text=True, timeout=1800, creationflags=NO_WINDOW)
    built = os.path.join(nxt, "release", "workshop-agent.exe")
    if p.returncode != 0 or not os.path.exists(built):
        return "agent: build failed, kept the running version: " + (p.stderr or p.stdout)[-300:]
    stop_agent()
    time.sleep(2)
    os.makedirs(os.path.dirname(AGENT_EXE), exist_ok=True)
    if os.path.exists(AGENT_EXE):
        shutil.copy2(AGENT_EXE, AGENT_EXE + ".previous")
    shutil.copy2(built, AGENT_EXE)
    ok = start_agent()
    if not ok and os.path.exists(AGENT_EXE + ".previous"):
        stop_agent()
        shutil.copy2(AGENT_EXE + ".previous", AGENT_EXE)
        start_agent()
        return f"agent: {want[:7]} did not start, went back to the previous build"
    return f"agent: updated to {want[:7]}"


# ---------------------------------------------------------------- this dashboard
def fetch_dashboard(sha, token):
    """Download AgentDashboard at sha into a temp folder. Returns the repo root inside it."""
    req = urllib.request.Request(f"https://api.github.com/repos/{DASH_REPO}/tarball/{sha}",
                                 headers={"Authorization": "Bearer " + token, "User-Agent": "workshop-dashboard"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    tmp = tempfile.mkdtemp(prefix="dash-")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        for m in t.getmembers():                       # stay inside tmp
            if m.name.startswith("/") or ".." in m.name.split("/") or not (m.isfile() or m.isdir()):
                continue
            t.extract(m, tmp)
    top = next(os.scandir(tmp)).path
    return top


def imports_ok(app_dir):
    """The new copy must at least import (server, gate, agent) before it replaces this one."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import server; sys.modules.setdefault('server', server); "
            "import gate, agent")
    p = subprocess.run([sys.executable, "-c", code, app_dir], capture_output=True, text=True, timeout=120,
                       creationflags=NO_WINDOW)
    return p.returncode == 0, (p.stderr or "")[-300:]


def update_dashboard(token):
    want = main_sha(DASH_REPO, token)
    try:
        with open(MARK, encoding="utf-8") as f:
            have = f.read().strip()
    except OSError:
        have = ""
    if not have:                      # first run: this copy was synced by hand from main
        with open(MARK, "w", encoding="utf-8") as f:
            f.write(want)
        return None
    if have == want:
        return None
    top = fetch_dashboard(want, token)
    new_app = os.path.join(top, "app")
    ok, err = imports_ok(new_app)
    if not ok:
        shutil.rmtree(os.path.dirname(top), ignore_errors=True)
        return f"dashboard: {want[:7]} does not start ({err}); kept {have[:7]}"
    backup = os.path.join(ROOT, f"dashboard-backup-{datetime.now():%Y%m%d-%H%M%S}")
    shutil.copytree(HERE, backup, ignore=shutil.ignore_patterns("gate-logs", "__pycache__", "*.log"))
    shutil.copytree(new_app, HERE, dirs_exist_ok=True)
    pc_agent = os.path.join(top, "pc", "pc_agent.py")
    if os.path.exists(pc_agent):
        shutil.copy2(pc_agent, os.path.join(HERE, "pc_agent.py"))
    shutil.rmtree(os.path.dirname(top), ignore_errors=True)
    with open(MARK, "w", encoding="utf-8") as f:
        f.write(want)
    log(f"dashboard: updated {have[:7]} -> {want[:7]} (backup {os.path.basename(backup)}), restarting")
    restart_self()
    return None


def restart_self():
    """Restart the cloud link and this server on the new files. The new server waits for this one's port."""
    S.run(["powershell", "-NoProfile", "-Command",
           "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'dashboard\\\\pc_agent\\.py' } | "
           "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"], timeout=60)
    spawn([pythonw(), os.path.join(HERE, "pc_agent.py")], HERE)
    spawn([pythonw(), os.path.join(HERE, "server.py"), "--no-ensure", "--after-update"], HERE)
    time.sleep(1)
    os._exit(0)


# ---------------------------------------------------------------- loop
def tick():
    token = S.token_cached()
    if not agent_up() and os.path.exists(AGENT_EXE):
        log("agent: not answering, starting it" + ("" if start_agent() else " (did not come up)"))
    if not token:
        return
    if not idle():
        return
    state["requested"] = None         # the PC is free: this turn does what was asked
    state["error"] = None
    for step in (update_agent, update_dashboard):
        state["updating"] = "Workshop Agent" if step is update_agent else "Dashboard"
        try:
            msg = step(token)
            if msg:
                log(msg)
        except Exception as e:  # noqa: BLE001
            state["error"] = f"{step.__name__}: {e}"
            log(state["error"])
        finally:
            state["updating"] = None


def loop():
    time.sleep(20)                    # let the server settle after start
    while True:
        try:
            tick()
        except Exception as e:  # noqa: BLE001
            log(f"tick: {e}")
        kick.wait(RETRY if state["requested"] else EVERY)
        kick.clear()


def start():
    if os.name != "nt":               # the cloud copy never updates itself this way
        return
    threading.Thread(target=loop, daemon=True, name="autoupdate").start()


if __name__ == "__main__":
    print(json.dumps(state))

"""Workshop PC agent: links this PC to the cloud copy of the dashboard (Oracle Cloud).

Every few seconds it sends the PC's runner state (WSL, runner services, CPU/RAM, which runner is busy) to the
cloud, answers requests for live runner logs, and runs Start/Stop runners pressed in the cloud dashboard.
(The cloud dashboard's code comes from the GitHub repo Maniatramco/AgentDashboard, deployed on merge to main.)
It signs every request with this PC's GitHub login (gh, Maniatramco); the cloud checks it with GitHub.
Settings: cloud.json next to this file (written by Setup-Cloud.ps1).
"""
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import server as S  # noqa: E402

LOG = os.path.join(HERE, "pc_agent.log")


def log(msg):
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 500_000:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:  # noqa: BLE001
        pass


def cfg():
    with open(os.path.join(HERE, "cloud.json"), encoding="utf-8-sig") as f:
        return json.load(f)


URL = cfg()["url"].rstrip("/")
_tok = {"at": 0, "v": None}


def token():
    if time.time() - _tok["at"] > 300 or not _tok["v"]:
        _tok.update(at=time.time(), v=S.gh_token())
    return _tok["v"]


def call(method, path, body=None, raw=None, ctype="application/json", timeout=30, extra=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    headers = {"Authorization": "Bearer " + (token() or ""), "User-Agent": "workshop-pc-agent", **(extra or {})}
    if data is not None:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(URL + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


# ---------------------------------------------------------------- PC state -> cloud
def push_loop():
    keep = {"at": 0, "v": False}
    cfg_sent = None
    while True:
        try:
            wsl = S.wsl_running()
            if time.time() - keep["at"] > 30:
                keep.update(at=time.time(), v=bool(S.keepalive_pids()))
            probe, _ = S.probe_pc()
            res = call("POST", "/pc/push", {
                "wsl_up": wsl, "keepalive": keep["v"], "pc": S.pc_stats(wsl), "services": S.service_states(wsl),
                "probe": {k: sorted(v) for k, v in probe.items()}, "agent_at": time.time()})
            c = cfg()
            key = (c.get("client_id"), c.get("client_secret"))
            if key[0] and key[1] and (cfg_sent != key or not res.get("oauth")):
                call("POST", "/pc/config", {"client_id": key[0], "client_secret": key[1]})
                cfg_sent = key
                log("sent sign-in settings")
        except Exception as e:  # noqa: BLE001
            log(f"push: {e}")
            time.sleep(10)
        time.sleep(6)


# ---------------------------------------------------------------- requests from the cloud
def runner_log(name, lines):
    S.state["snapshot"] = {"runners": [{"name": name}]}   # server.runner_log only reads names it knows
    return S.runner_log(name, min(int(lines), 60000))


def handle(c):
    try:
        if c.get("type") == "log":
            name = str(c.get("runner", ""))
            call("POST", "/pc/log", {"runner": name, "lines": c.get("lines", 400), "result": runner_log(name, c.get("lines", 400))},
                 timeout=120)
        elif c.get("type") == "start":
            log("start runners (from cloud)")
            S.ensure_runners()
        elif c.get("type") == "stop":
            log("stop runners (from cloud)")
            S.stop_runners()
    except Exception:  # noqa: BLE001
        log("command: " + traceback.format_exc(limit=2))


def command_loop():
    while True:
        try:
            for c in call("GET", "/pc/wait", timeout=40).get("commands", []):
                threading.Thread(target=handle, args=(c,), daemon=True).start()
        except Exception as e:  # noqa: BLE001
            log(f"wait: {e}")
            time.sleep(5)


def main():
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 8766))   # only one agent at a time
    except OSError:
        return
    log(f"agent started for {URL}")
    S.cpu_percent()
    threading.Thread(target=command_loop, daemon=True).start()
    push_loop()


if __name__ == "__main__":
    main()

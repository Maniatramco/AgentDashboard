"""Read-only look at the PC from the cloud, so nobody needs a Claude session on the PC to read a log.

The cloud asks (POST /pc/ask, owner's GitHub token only), pc_agent.py answers with answer() below. Only reads:
  status            what runs, which version, newest logs
  file  name=...    the end of one log in this folder, gate-logs/ or agent-logs/ (nothing else)
  api   path=...    a GET on this PC's dashboard API (127.0.0.1:8765/api/...)
"""
import ctypes
import json
import os
import re
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
FILE_RE = re.compile(r"^(?:(gate-logs|agent-logs)/)?[A-Za-z0-9][A-Za-z0-9_.\-]*\.(?:log|txt|json)$")
TOP_FILES = {"deployed.txt", "agent-state.json", "coordinator.json"}   # top-level non-.log files that may be read
DASH = "http://127.0.0.1:" + os.environ.get("WORKSHOP_PORT", "8765")
AGENT = "http://127.0.0.1:" + os.environ.get("WORKSHOP_AGENT_PORT", "8770")


def _decode(raw):
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or (len(raw) > 8 and raw[1:8:2] == b"\0\0\0\0"):
        return raw.decode("utf-16", "replace")          # wsl.exe writes UTF-16
    return raw.decode("utf-8", "replace")


def read_file(name, lines=200):
    name = str(name or "").replace("\\", "/")
    m = FILE_RE.match(name)
    if not m or ".." in name or (not m.group(1) and not name.endswith(".log") and name not in TOP_FILES):
        return {"error": "Only logs in the dashboard folder, gate-logs/ or agent-logs/ can be read."}
    path = os.path.join(HERE, *name.split("/"))
    if not os.path.isfile(path):
        return {"error": "not found", "name": name}
    lines = max(1, min(int(lines or 200), 5000))
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        f.seek(max(0, size - 2_000_000))
        text = _decode(f.read())
    out = text.replace("\r\n", "\n").split("\n")
    return {"name": name, "size": size, "modified": _iso(os.path.getmtime(path)), "lines": out[-lines:]}


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _newest(folder, n=15):
    d = os.path.join(HERE, folder) if folder else HERE
    try:
        es = [e for e in os.scandir(d) if e.is_file() and (folder or e.name.endswith(".log"))]
    except OSError:
        return []
    es.sort(key=lambda e: e.stat().st_mtime, reverse=True)
    return [{"name": (folder + "/" if folder else "") + e.name, "size": e.stat().st_size,
             "modified": _iso(e.stat().st_mtime)} for e in es[:n]]


def _up(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001
        return None


def _uptime():
    try:
        return int(ctypes.windll.kernel32.GetTickCount64() / 1000)   # noqa: attribute exists on Windows only
    except Exception:  # noqa: BLE001
        try:
            with open("/proc/uptime") as f:
                return int(float(f.read().split()[0]))
        except OSError:
            return None


def status():
    up = _uptime()
    try:
        with open(os.path.join(HERE, "deployed.txt"), encoding="utf-8") as f:
            deployed = f.read().strip()
    except OSError:
        deployed = None
    return {"now": _iso(time.time()), "booted": _iso(time.time() - up) if up is not None else None,
            "deployed": deployed, "dashboard_http": _up(DASH + "/api/versions"), "agent_http": _up(AGENT + "/"),
            "logs": _newest(""), "gate_logs": _newest("gate-logs"), "agent_logs": _newest("agent-logs")}


def api(path):
    path = str(path or "")
    if not path.startswith("/api/") or ".." in path or "//" in path:
        return {"error": "Only GET /api/... on this PC's dashboard."}
    try:
        with urllib.request.urlopen(DASH + path, timeout=30) as r:
            body = r.read(5_000_000)
            status_code = r.status
    except urllib.error.HTTPError as e:
        body, status_code = e.read(200_000), e.code
    except Exception as e:  # noqa: BLE001
        return {"error": f"dashboard not answering ({e.__class__.__name__})"}
    try:
        return {"status": status_code, "json": json.loads(body)}
    except ValueError:
        return {"status": status_code, "text": body.decode("utf-8", "replace")[:200_000]}


def answer(c):
    what = c.get("what")
    if what == "status":
        return status()
    if what == "file":
        return read_file(c.get("name"), c.get("lines", 200))
    if what == "api":
        return api(c.get("path"))
    return {"error": "what must be status, file or api"}

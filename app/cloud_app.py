"""Workshop dashboard - cloud copy (Oracle Cloud, Always Free VM).

Runs the PC's own server.py (same page, same GitHub features) with these changes:
  * Sign-in: only the GitHub account Maniatramco (GitHub OAuth). Everything else gets the sign-in page.
  * GitHub token: the one the PC agent sends (gh login of Maniatramco); kept in /opt/workshop/data (chmod 600).
  * PC data (WSL, runner services, CPU/RAM, live runner logs) comes from the PC agent (pc_agent.py).
    Start/Stop runners are passed to the PC agent. When the PC is off, those parts show as offline.
Listens on 127.0.0.1:8765; Caddy in front does HTTPS.
"""
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
DATA = os.environ.get("WORKSHOP_DATA", "/opt/workshop/data")
DOMAIN = os.environ.get("WORKSHOP_DOMAIN", "")

import server as S  # noqa: E402  (the PC dashboard, unchanged)

OWNER_L = S.OWNER.lower()
SESSION_DAYS = 30


# ---------------------------------------------------------------- small storage helpers (files are 600)
def jload(name, default):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def jsave(name, data):
    p = os.path.join(DATA, name)
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(p + ".tmp", p)


SECRET = jload("secret.json", {}).get("k")
if not SECRET:
    SECRET = secrets.token_hex(32)
    jsave("secret.json", {"k": SECRET})


# ---------------------------------------------------------------- GitHub identity
_who = {}


def github_login(token):
    h = hashlib.sha256(token.encode()).hexdigest()
    c = _who.get(h)
    if c and c[0] > time.time():
        return c[1]
    try:
        req = urllib.request.Request("https://api.github.com/user", headers={
            "Authorization": "Bearer " + token, "User-Agent": "workshop-cloud", "Accept": "application/vnd.github+json"})
        login = json.load(urllib.request.urlopen(req, timeout=15)).get("login", "")
    except Exception:  # noqa: BLE001
        login = ""
    _who[h] = (time.time() + (600 if login else 20), login)
    return login


def is_owner_token(auth_header):
    if not auth_header.startswith("Bearer "):
        return None
    tok = auth_header[7:].strip()
    return tok if tok and github_login(tok).lower() == OWNER_L else None


# ---------------------------------------------------------------- token for GitHub API calls
_token = {"v": jload("token.json", {}).get("v")}


def set_token(t):
    if t and t != _token["v"]:
        _token["v"] = t
        jsave("token.json", {"v": t})
        S._tok.update(at=0, v=None)


S.gh_token = lambda: _token["v"]


# ---------------------------------------------------------------- PC data (pushed by pc_agent.py)
pc = {"at": 0, "data": {}}
cmd_cond = threading.Condition()
commands = []
log_cache = {}     # runner -> (at, lines, result)
log_waiters = {}   # runner -> [Event]


def pc_online():
    return time.time() - pc["at"] < 30


def send_cmd(c):
    with cmd_cond:
        commands.append(c)
        cmd_cond.notify_all()


# ---------------------------------------------------------------- Workshop Agent relay
# The Workshop Agent runs on the PC (127.0.0.1:8770, Claude Code with Mani's sign-in). From a phone it's reached at
# /agent/ on this site, behind the same GitHub sign-in: each request goes to the PC over the /pc/wait channel the PC
# already keeps open, and pc_agent.py sends the answer back in pieces (chat answers stream as Claude writes).
import queue  # noqa: E402
agent_reqs = {}    # id -> Queue of {"status", "ctype", "data" (base64), "done"}


def relay_to_pc(method, path, body, ctype):
    rid = secrets.token_urlsafe(12)
    q = queue.Queue()
    agent_reqs[rid] = q
    send_cmd({"type": "agent", "id": rid, "method": method, "path": path, "ctype": ctype,
              "body": base64.b64encode(body or b"").decode()})
    return rid, q


def _pc_stats(wsl_up):
    d = pc["data"].get("pc") if pc_online() else None
    if d:
        return d
    return {"cpu_percent": None, "cpu_count": None, "win_ram_total": 0, "win_ram_used": 0,
            "disk_total": 0, "disk_used": 0, "wsl": None, "pc_offline": True}


def _probe_pc():
    p = pc["data"].get("probe") or {} if pc_online() else {}
    res = {k: set(p.get(k, [])) for k in ("busy", "claude", "browser", "queue")}
    return res, S.wsl_running()


def _runner_log(name, lines=400):
    if not S.wsl_running():
        return {"source": "off", "lines": [],
                "note": "Your PC is offline, so live runner logs aren't available." if not pc_online() else "WSL is not running."}
    lines = int(lines)
    c = log_cache.get(name)
    if c and time.time() - c[0] < 4 and c[1] >= lines:
        return c[2]
    ev = threading.Event()
    log_waiters.setdefault(name, []).append(ev)
    send_cmd({"type": "log", "runner": name, "lines": lines})
    ev.wait(12)
    c = log_cache.get(name)
    return c[2] if c else {"source": "none", "lines": [], "note": "Your PC did not answer in time."}


S.run = lambda *a, **k: (1, "")
S.cpu_percent = lambda: None
S.wsl_running = lambda: pc_online() and bool(pc["data"].get("wsl_up"))
S.keepalive_pids = lambda: [1] if pc_online() and pc["data"].get("keepalive") else []
S.pc_stats = _pc_stats
S.service_states = lambda wsl_up: (pc["data"].get("services") or {}) if pc_online() and wsl_up else {}
S.probe_pc = _probe_pc
S.runner_log = _runner_log
S.ensure_runners = lambda: send_cmd({"type": "start"})
S.stop_runners = lambda: send_cmd({"type": "stop"})
S.install_queue_tool = lambda: False   # the PC installs it


def _cancel_ticket(ticket):
    """The queue lives in WSL on the PC: pass the cancel on. True when the PC is connected to take it."""
    if not pc_online():
        return False
    send_cmd({"type": "queue_cancel", "ticket": ticket})
    return True


S.cancel_ticket = _cancel_ticket
_orig_snapshot = S.build_snapshot


def _snapshot():
    snap = _orig_snapshot()
    if not _token["v"] and snap.get("error", "").startswith("gh is not logged in"):
        snap["error"] = "Waiting for your PC to connect for the first time (start the Workshop agent on your PC)."
    snap["pc_online"] = pc_online()
    return snap


S.build_snapshot = _snapshot
_orig_settings = S.settings
S.settings = lambda: {**_orig_settings(), "auto_retry": False}   # the PC's watchdog does retries, not both
S.SETTINGS_FILE = os.path.join(DATA, "settings.json")
S.COORD_FILE = os.path.join(DATA, "coordinator.json")   # the coordinator's log and finished list   # default model, plan first, UI version: kept across deploys


# ---------------------------------------------------------------- sign-in (GitHub OAuth, Maniatramco only)
def _b64(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def make_session(login):
    payload = _b64(json.dumps({"u": login, "exp": int(time.time()) + SESSION_DAYS * 86400}).encode())
    sig = _b64(hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).digest())
    return payload + "." + sig


def read_cookies(header):
    out = {}
    for part in (header or "").split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            out[k] = v
    return out


def session_ok(cookie_header):
    v = read_cookies(cookie_header).get("ws_session", "")
    if "." not in v:
        return False
    payload, sig = v.rsplit(".", 1)
    good = _b64(hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, good):
        return False
    try:
        d = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:  # noqa: BLE001
        return False
    return d.get("u", "").lower() == OWNER_L and d.get("exp", 0) > time.time()


def oauth_cfg():
    return jload("oauth.json", {})


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Workshop</title><style>
:root{--bg:#f6f5f2;--card:#fff;--ink:#1d1b18;--mute:#6b665e;--acc:#1d1b18}
@media (prefers-color-scheme:dark){:root{--bg:#141311;--card:#1e1c1a;--ink:#f2efe9;--mute:#a39d93;--acc:#f2efe9}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--ink);
font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:16px;box-sizing:border-box}
.card{background:var(--card);border-radius:18px;padding:36px 32px;max-width:380px;width:100%;box-shadow:0 10px 40px #0002;text-align:center}
h1{margin:0 0 6px;font-size:24px}p{color:var(--mute);margin:0 0 24px}
a.btn{display:inline-flex;gap:10px;align-items:center;justify-content:center;background:var(--acc);color:var(--bg);
text-decoration:none;font-weight:600;border-radius:12px;padding:12px 20px;width:100%;box-sizing:border-box}
</style></head><body><div class="card"><h1>Workshop</h1><p>%MSG%</p>%BTN%</div></body></html>"""
GH_ICON = ('<svg width="20" height="20" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 '
           '3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38v-1.33c-2.23.48-2.7-1.07-2.7-1.07-.36-.92-.89-1.17-.89-1.17-.73-.5.06-.49.06-.49'
           '.81.06 1.23.83 1.23.83.72 1.23 1.88.87 2.34.67.07-.52.28-.87.51-1.07-1.78-.2-3.65-.89-3.65-3.95 0-.87.31-1.59.82-2.15-.08-.2'
           '-.36-1.02.08-2.12 0 0 .67-.21 2.2.82a7.6 7.6 0 0 1 4 0c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 '
           '2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48v2.2c0 .21.15.46.55.38A8 8 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg>')


def page(msg, button=True, nxt=""):
    start = "/login/start?next=/agent/" if nxt == "/agent/" else "/login/start"
    btn = f'<a class="btn" href="{start}">{GH_ICON}Sign in with GitHub</a>' if button else ""
    return PAGE.replace("%MSG%", msg).replace("%BTN%", btn).encode()


# ---------------------------------------------------------------- HTTP
class Handler(S.Handler):
    def _ok_origin(self):
        return self.headers.get("Host", "") == DOMAIN

    def _authed(self):
        return session_ok(self.headers.get("Cookie", ""))

    def _redirect(self, to, cookies=()):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Cache-Control", "no-store")
        for c in cookies:
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self, limit):
        n = int(self.headers.get("Content-Length", "0"))
        if n > limit:
            raise ValueError("too large")
        return json.loads(self.rfile.read(n) or b"{}")

    # ---- sign-in pages
    def _login_routes(self):
        p = urllib.parse.urlparse(self.path)
        if p.path == "/login":
            if not oauth_cfg().get("client_id"):
                return self._send(200, page("Almost ready. Finish the setup on your PC to turn on sign-in.", False),
                                  "text/html; charset=utf-8")
            nxt = urllib.parse.parse_qs(p.query).get("next", [""])[0]
            return self._send(200, page("Your app workshop. Private: only Maniatramco can sign in.", True, nxt), "text/html; charset=utf-8")
        if p.path == "/login/start":
            cfg = oauth_cfg()
            if not cfg.get("client_id"):
                return self._redirect("/login")
            st = secrets.token_urlsafe(24)
            q = urllib.parse.urlencode({"client_id": cfg["client_id"], "redirect_uri": f"https://{DOMAIN}/oauth/callback",
                                        "state": st, "allow_signup": "false"})
            nxt = "agent" if urllib.parse.parse_qs(p.query).get("next", [""])[0] == "/agent/" else "home"
            return self._redirect("https://github.com/login/oauth/authorize?" + q,
                                  [f"ws_state={st}; Path=/oauth; Max-Age=600; Secure; HttpOnly; SameSite=Lax",
                                   f"ws_next={nxt}; Path=/oauth; Max-Age=600; Secure; HttpOnly; SameSite=Lax"])
        if p.path == "/oauth/callback":
            q = urllib.parse.parse_qs(p.query)
            st = read_cookies(self.headers.get("Cookie", "")).get("ws_state")
            if not st or q.get("state", [""])[0] != st or "code" not in q:
                return self._send(400, page("Sign-in expired. Please try again."), "text/html; charset=utf-8")
            cfg = oauth_cfg()
            try:
                req = urllib.request.Request("https://github.com/login/oauth/access_token", method="POST",
                                             data=urllib.parse.urlencode({"client_id": cfg["client_id"],
                                                                          "client_secret": cfg["client_secret"],
                                                                          "code": q["code"][0]}).encode(),
                                             headers={"Accept": "application/json", "User-Agent": "workshop-cloud"})
                at = json.load(urllib.request.urlopen(req, timeout=15)).get("access_token", "")
            except Exception:  # noqa: BLE001
                at = ""
            login = github_login(at) if at else ""
            if login.lower() != OWNER_L:
                return self._send(403, page("This workshop is private.", False), "text/html; charset=utf-8")
            back = "/agent/" if read_cookies(self.headers.get("Cookie", "")).get("ws_next") == "agent" else "/"
            return self._redirect(back, [f"ws_session={make_session(login)}; Path=/; Max-Age={SESSION_DAYS * 86400}; "
                                        "Secure; HttpOnly; SameSite=Lax",
                                        "ws_state=; Path=/oauth; Max-Age=0; Secure; HttpOnly; SameSite=Lax"])
        if p.path == "/logout":
            return self._redirect("/login", ["ws_session=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax"])
        return None

    # ---- PC agent (authenticated with the Maniatramco gh token)
    def _pc(self, method):
        tok = is_owner_token(self.headers.get("Authorization", ""))
        if not tok:
            return self._send(404, {"error": "not found"})
        if method == "POST" and self.path == "/pc/ask":
            return self._ask()             # a reader, not the PC: its token is not kept
        set_token(tok)
        if method == "GET" and self.path == "/pc/wait":
            with cmd_cond:
                if not commands:
                    cmd_cond.wait(25)
                out = commands[:]
                commands.clear()
            return self._send(200, {"commands": out})
        if method == "POST" and self.path == "/pc/push":
            pc["data"] = self._body(2_000_000)
            pc["at"] = time.time()
            return self._send(200, {"ok": True, "oauth": bool(oauth_cfg().get("client_id"))})
        if method == "POST" and self.path == "/pc/log":
            b = self._body(40_000_000)
            name = b.get("runner", "")
            log_cache[name] = (time.time(), int(b.get("lines", 0)), b.get("result") or {})
            for ev in log_waiters.pop(name, []):
                ev.set()
            return self._send(200, {"ok": True})
        if method == "POST" and self.path == "/pc/agent":
            b = self._body(20_000_000)
            q = agent_reqs.get(b.get("id", ""))
            if q:
                q.put(b)
            return self._send(200, {"ok": bool(q)})
        if method == "POST" and self.path == "/pc/config":
            b = self._body(10_000)
            if b.get("client_id") and b.get("client_secret"):
                jsave("oauth.json", {"client_id": b["client_id"].strip(), "client_secret": b["client_secret"].strip()})
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})

    def _ask(self):
        """Read-only questions to the PC (diag.py on the PC): {"what": "status"}, {"what": "file", "name": "gate-logs/x.log",
        "lines": 200} or {"what": "api", "path": "/api/agent"}. Lets Claude read PC logs with no Claude session on the PC."""
        try:
            b = self._body(10_000)
        except ValueError:
            return self._send(400, {"error": "bad request"})
        if b.get("what") not in ("status", "file", "api"):
            return self._send(400, {"error": "what must be status, file or api"})
        if not pc_online():
            return self._send(503, {"error": "Your PC isn't connected right now.", "last_seen_s": int(time.time() - pc["at"]) if pc["at"] else None})
        rid = secrets.token_urlsafe(12)
        q = queue.Queue()
        agent_reqs[rid] = q
        try:
            send_cmd({"type": "diag", "id": rid, "what": b["what"], "name": str(b.get("name", ""))[:300],
                      "lines": b.get("lines") if isinstance(b.get("lines"), int) else 200, "path": str(b.get("path", ""))[:300]})
            try:
                a = q.get(timeout=45)
            except queue.Empty:
                return self._send(504, {"error": "Your PC didn't answer in time."})
            return self._send(200, a.get("result") or {})
        finally:
            agent_reqs.pop(rid, None)

    def _agent(self, method):
        """/agent/... -> the Workshop Agent on the PC. Signed-in owner only; POSTs only from this site's own pages."""
        if self.path.split("?")[0] == "/agent":
            return self._redirect("/agent/")
        origin = self.headers.get("Origin")
        if method == "POST" and origin and origin != "https://" + DOMAIN:
            return self._send(403, {"error": "forbidden"})
        if not pc_online():
            return self._send(503, {"error": "Your PC isn't connected right now, so the agent can't answer. It reconnects by itself when the PC is on."})
        body = b""
        if method == "POST":
            n = int(self.headers.get("Content-Length", "0"))
            if n > 2_000_000:
                return self._send(413, {"error": "too large"})
            body = self.rfile.read(n)
        rid, q = relay_to_pc(method, self.path[len("/agent"):] or "/", body, self.headers.get("Content-Type", ""))
        try:
            try:
                first = q.get(timeout=40)
            except queue.Empty:
                return self._send(504, {"error": "Your PC didn't answer in time. Try again."})
            self.send_response(int(first.get("status", 200)))
            self.send_header("Content-Type", first.get("ctype") or "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True   # no length: the body ends when the PC says done
            piece = first
            while True:
                if piece.get("data"):
                    self.wfile.write(base64.b64decode(piece["data"]))
                    self.wfile.flush()
                if piece.get("done"):
                    return None
                try:
                    piece = q.get(timeout=180)
                except queue.Empty:
                    return None
        except (BrokenPipeError, ConnectionResetError):
            return None
        finally:
            agent_reqs.pop(rid, None)

    def do_GET(self):
        if self.path.startswith("/pc/"):
            return self._pc("GET")
        if self.path.split("?")[0] == "/.well-known/assetlinks.json":
            # Public on purpose: lets the Android app (Trusted Web Activity) open the site full screen.
            try:
                with open(os.path.join(HERE, "static", "assetlinks.json"), "rb") as f:
                    return self._send(200, f.read(), "application/json")
            except OSError:
                return self._send(404, {"error": "not found"})
        r = self._login_routes()
        if r is not None or self.path.split("?")[0] in ("/login", "/login/start", "/oauth/callback", "/logout"):
            return r
        if not self._authed():
            if self.path.startswith("/api/") or self.path.startswith("/agent/api/"):
                return self._send(401, {"error": "Please sign in again."})
            return self._redirect("/login?next=/agent/" if self.path.startswith("/agent") else "/login")
        if self.path == "/agent" or self.path.startswith("/agent/") or self.path.startswith("/agent?"):
            return self._agent("GET")
        return super().do_GET()

    def do_POST(self):
        if self.path.startswith("/pc/"):
            return self._pc("POST")
        if not self._authed():
            return self._send(401, {"error": "Please sign in again."})
        if self.path.startswith("/agent/"):
            return self._agent("POST")
        if self.path == "/api/ensure":
            return self._send(200, {"ok": True})
        return super().do_POST()


def main():
    if not DOMAIN:
        sys.exit("WORKSHOP_DOMAIN is not set")
    server = S.ThreadingHTTPServer(("127.0.0.1", S.PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=S.refresher, daemon=True).start()
    threading.Thread(target=S.watchdog_loop, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()

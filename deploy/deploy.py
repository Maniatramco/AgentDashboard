"""Workshop cloud: receives a new dashboard build from GitHub Actions (POST /deploy) and restarts the dashboard.

Only accepted from the deploy workflow of Maniatramco/AgentDashboard on main: the request carries a
GitHub Actions OIDC token, which is checked against GitHub's signing keys. No shared secret is stored anywhere.
Listens on 127.0.0.1 only; Caddy forwards /deploy here over HTTPS.
"""
import io
import json
import os
import shutil
import subprocess
import tarfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt  # python3-jwt (PyJWT) + python3-cryptography

REPO = "maniatramco/agentdashboard"
AUDIENCE = "workshop-deploy"
ISSUER = "https://token.actions.githubusercontent.com"
APP = "/opt/workshop/app"
STAMP = "/opt/workshop/data/deploy.json"
KEEP = ("settings.json", "watchdog.json")
jwks = jwt.PyJWKClient(ISSUER + "/.well-known/jwks", cache_keys=True)


def verified(auth):
    if not auth.startswith("Bearer "):
        return None
    tok = auth[7:].strip()
    try:
        key = jwks.get_signing_key_from_jwt(tok).key
        c = jwt.decode(tok, key, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER)
    except Exception:  # noqa: BLE001
        return None
    if c.get("repository", "").lower() == REPO and c.get("ref") == "refs/heads/main":
        return c
    return None


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        claims = verified(self.headers.get("Authorization", "")) if self.path == "/deploy" else None
        if not claims:
            return self._send(404, {"error": "not found"})
        n = int(self.headers.get("Content-Length", "0"))
        if n <= 0 or n > 30_000_000:
            return self._send(413, {"error": "too large"})
        blob = self.rfile.read(n)
        tmp = APP + ".new"
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as t:
            for m in t.getmembers():
                name = os.path.normpath(m.name)
                if not m.isfile() or name.startswith(("/", "..")):
                    continue
                dest = os.path.join(tmp, name)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with t.extractfile(m) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
        if not os.path.exists(os.path.join(tmp, "cloud_app.py")):
            return self._send(400, {"error": "cloud_app.py missing"})
        for keep in KEEP:   # files the running dashboard writes itself
            if os.path.exists(os.path.join(APP, keep)):
                shutil.copy2(os.path.join(APP, keep), os.path.join(tmp, keep))
        old = APP + ".old"
        shutil.rmtree(old, ignore_errors=True)
        if os.path.exists(APP):
            os.rename(APP, old)
        os.rename(tmp, APP)
        info = {"commit": claims.get("sha"), "run": claims.get("run_id"), "by": claims.get("actor"), "at": time.time()}
        with open(STAMP, "w") as f:
            json.dump(info, f)
        subprocess.run(["pkill", "-f", "cloud_app.py"])  # systemd starts it again with the new files
        return self._send(200, {"ok": True, **info})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8081), H).serve_forever()

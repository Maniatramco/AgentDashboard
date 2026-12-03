"""Read-only PC look from the cloud (POST /pc/ask -> PC -> diag.py). Run: python3 tests/diag_test.py
Starts the real cloud server on a free port and plays the PC side with the real diag.answer().
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)
os.environ["WORKSHOP_DATA"] = tempfile.mkdtemp()
os.environ["WORKSHOP_DOMAIN"] = "test.local"
import diag  # noqa: E402
import cloud_app as C  # noqa: E402


class Files(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.d, "gate-logs"))
        diag.HERE = self.d

    def write(self, name, data):
        with open(os.path.join(self.d, *name.split("/")), "wb") as f:
            f.write(data)

    def test_reads_only_logs_in_the_allowed_folders(self):
        self.write("gate-logs/Maniatramco__Lapi-abc-ci-ok.log", b"one\r\ntwo\r\nthree\r\n")
        self.write("cloud.json", b'{"client_secret":"x"}')
        r = diag.read_file("gate-logs\\Maniatramco__Lapi-abc-ci-ok.log", 2)
        self.assertEqual(r["lines"], ["three", ""])
        for bad in ("cloud.json", "../server.py", "gate-logs/../cloud.json", "C:/x.log", "server.py", "x/y.log"):
            self.assertIn("error", diag.read_file(bad), bad)
        self.assertEqual(diag.read_file("autoupdate.log")["error"], "not found")

    def test_utf16_log_from_wsl_is_decoded(self):
        self.write("agent-plan.log", "stage=planning\r\nE_INVALIDARG\r\n".encode("utf-16-le"))
        self.assertEqual(diag.read_file("agent-plan.log")["lines"][:2], ["stage=planning", "E_INVALIDARG"])

    def test_status_lists_newest_logs(self):
        self.write("deployed.txt", b"8a56baf\n")
        self.write("gate-logs/a.log", b"x")
        s = diag.status()
        self.assertEqual(s["deployed"], "8a56baf")
        self.assertEqual([x["name"] for x in s["gate_logs"]], ["gate-logs/a.log"])
        self.assertIn("booted", s)

    def test_api_is_get_on_local_api_only(self):
        self.assertIn("error", diag.api("/agent/x"))
        self.assertIn("error", diag.api("/api/../x"))


class Cloud(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        C.is_owner_token = lambda h: "tok" if h == "Bearer good" else None
        C.set_token = lambda t: (_ for _ in ()).throw(AssertionError("a reader's token must not be kept"))
        srv = C.S.ThreadingHTTPServer(("127.0.0.1", 0), C.Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{srv.server_address[1]}"
        cls.d = tempfile.mkdtemp()
        with open(os.path.join(cls.d, "pc_agent.log"), "w") as f:
            f.write("agent started\n")

    def ask(self, body, auth="Bearer good"):
        req = urllib.request.Request(self.url + "/pc/ask", data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def pc_answers_once(self):
        """What pc_agent.py does: take the command, answer it with diag.answer, post it to /pc/agent."""
        def run():
            for _ in range(100):
                with C.cmd_cond:
                    cmds = C.commands[:]
                    C.commands.clear()
                for c in cmds:
                    diag.HERE = self.d
                    q = C.agent_reqs.get(c["id"])
                    if q:
                        q.put({"id": c["id"], "result": diag.answer(c), "done": True})
                    return
                time.sleep(0.05)
        threading.Thread(target=run, daemon=True).start()

    def test_round_trip(self):
        C.pc["at"] = time.time()
        self.pc_answers_once()
        code, r = self.ask({"what": "file", "name": "pc_agent.log"})
        self.assertEqual(code, 200)
        self.assertEqual(r["lines"][0], "agent started")

    def test_only_owner_and_only_known_questions(self):
        C.pc["at"] = time.time()
        self.assertEqual(self.ask({"what": "status"}, auth="Bearer bad")[0], 404)
        self.assertEqual(self.ask({"what": "shell", "cmd": "rm"})[0], 400)

    def test_pc_offline(self):
        C.pc["at"] = 0
        code, r = self.ask({"what": "status"})
        self.assertEqual(code, 503)


if __name__ == "__main__":
    unittest.main(verbosity=2)

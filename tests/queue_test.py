"""Build queue: heavy builds on the PC run one after another, in the order they were requested, and can be cancelled.
Runs app/build-queue.sh for real in a temp folder (no WSL, no GitHub). Run: python3 tests/queue_test.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import server as S  # noqa: E402

TOOL = os.path.join(HERE, "..", "app", "build-queue.sh")


class QueueScript(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.q = os.path.join(self.dir, "q")
        with open(TOOL) as f:
            src = f.read().replace("BQ_DIR=/var/tmp/workshop-build-queue", "BQ_DIR=" + self.q)
        self.tool = os.path.join(self.dir, "queue.sh")
        with open(self.tool, "w") as f:
            f.write(src)

    def build(self, name, repo, ms, secs):
        log = os.path.join(self.dir, name + ".log")
        script = f'set -euo pipefail; . {self.tool}; bq_enter {repo} "Publish" {name} {ms}; echo "START $(date +%s%N)"; sleep {secs}; echo "END $(date +%s%N)"'
        return subprocess.Popen(["bash", "-c", script], stdout=open(log, "w"), stderr=subprocess.STDOUT), log

    def listq(self):
        return json.loads(subprocess.run(["bash", self.tool, "list"], capture_output=True, text=True).stdout or "[]")

    def times(self, log):
        d = {}
        for line in open(log):
            if line.startswith(("START", "END")):
                k, v = line.split()
                d[k] = int(v)
        return d

    def test_fifo_by_request_time_one_at_a_time(self):
        a, la = self.build("a", "Book", 1000, 4)
        time.sleep(0.8)
        c, lc = self.build("c", "Lapi", 3000, 1)     # arrives second but was asked for last
        time.sleep(0.3)
        b, lb = self.build("b", "little-kitchen", 2000, 1)
        time.sleep(1)
        q = self.listq()
        self.assertEqual([t["id"] for t in q], ["a", "b", "c"])
        self.assertEqual([t["state"] for t in q], ["building", "waiting", "waiting"])
        for p in (a, b, c):
            p.wait(40)
        ta, tb, tc = self.times(la), self.times(lb), self.times(lc)
        self.assertLessEqual(ta["END"], tb["START"])   # never two at once
        self.assertLessEqual(tb["END"], tc["START"])   # b before c: request order, not arrival order
        self.assertIn("position 2, behind Book (Publish)", open(lb).read())
        self.assertEqual(self.listq(), [])

    def test_cancel_waiting_and_building(self):
        a, la = self.build("a", "Book", 1000, 30)
        time.sleep(0.8)
        b, lb = self.build("b", "Lapi", 2000, 1)
        time.sleep(0.8)
        out = subprocess.run(["bash", self.tool, "cancel", "0000000002000-b"], capture_output=True, text=True).stdout
        self.assertIn("cancelled", out)
        self.assertEqual(b.wait(20), 1)
        self.assertIn("Cancelled from the dashboard while waiting", open(lb).read())
        subprocess.run(["bash", self.tool, "cancel", "0000000001000-a.json"], capture_output=True)
        self.assertNotEqual(a.wait(20), 0)
        self.assertNotIn("END", open(la).read())
        self.assertEqual(self.listq(), [])

    def test_runs_under_bash_e_when_the_queue_dir_is_not_ours(self):
        # Actions runs steps with bash -e, and the dashboard creates the folder as root, so the runner's chmod fails.
        # That must not end the release (Book run 47154910597 stopped with exit 1 and no message).
        shim = os.path.join(self.dir, "bin")
        os.makedirs(shim)
        with open(os.path.join(shim, "chmod"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(shim, "chmod"), 0o755)
        env = dict(os.environ, PATH=shim + ":" + os.environ["PATH"])
        r = subprocess.run(["bash", "-e", "-c", f". {self.tool}; bq_enter Book 'Publish (internal)'; echo BUILDING"],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("BUILDING", r.stdout)

    def test_dead_holder_is_dropped(self):
        os.makedirs(self.q)
        with open(os.path.join(self.q, "0000000000500-dead.json"), "w") as f:
            f.write('{"repo":"Book","id":"dead","pid":999999,"state":"building"}')
        b, lb = self.build("b", "Lapi", 2000, 0)
        self.assertEqual(b.wait(20), 0)
        self.assertNotIn("Waiting", open(lb).read())


class DashboardSide(unittest.TestCase):
    def test_build_queue_parse_and_order(self):
        probe = {"queue": {
            '0000000002000-r2.json {"repo":"Lapi","what":"Publish (alpha)","state":"waiting","requested_at":"t2","run_id":2,"run_url":"u2"}',
            '0000000001000-r1.json {"repo":"Book","what":"Publish (internal)","state":"building","requested_at":"t1","started_at":"s1","run_id":1}',
            '../../etc/passwd {"repo":"x"}',
            '0000000003000-bad.json not json'}}
        q = S.build_queue(probe)
        self.assertEqual([(t["ticket"], t["position"], t["state"]) for t in q],
                         [("0000000001000-r1", 1, "building"), ("0000000002000-r2", 2, "waiting")])

    def test_cancel_build(self):
        sent, dropped = [], []
        S.gh_send = lambda m, p, tok, body=None: (sent.append((m, p)) or (202, {}))
        S.cancel_ticket = lambda t: (dropped.append(t) or True)
        code, res = S.cancel_build({"ticket": "0000000001000-47144483042", "repo": "Book", "run_id": 47144483042}, "tok")
        self.assertEqual(code, 200)
        self.assertEqual(sent, [("POST", "repos/Maniatramco/Book/actions/runs/47144483042/cancel")])
        self.assertEqual(dropped, ["0000000001000-47144483042"])
        self.assertIn("GitHub is stopping the run", res["message"])
        sent.clear()
        code, _ = S.cancel_build({"ticket": "0000000001000-gate-Book-abc", "repo": "Book", "run_id": None}, "tok")
        self.assertEqual((code, sent), (200, []))    # a merge check has no GitHub run: only the ticket
        self.assertEqual(S.cancel_build({"ticket": "; rm -rf /"}, "tok")[0], 400)
        S.cancel_ticket = lambda t: False
        self.assertEqual(S.cancel_build({"ticket": "0000000001000-x", "repo": "Book"}, "tok")[0], 502)


class Coordinator(unittest.TestCase):
    def setUp(self):
        S.COORD_FILE = os.path.join(tempfile.mkdtemp(), "c.json")
        S._coord.update(tickets={}, logged=set(), built={}, done_ids=set(), cancelled=set(), log=[], done=[], loaded=True)

    def test_story(self):
        rel = lambda i, st="in_progress", **k: {"lane": "release", "id": i, "repo": "Book" if i == 1 else "Lapi", "workflow": "Publish to Google Play",
                                               "status": st, "created_at": "2026-12-03T16:00:0%dZ" % i, "rel_stage": 2, "step": "x", **k}
        q1 = {"ticket": "0000000001000-1", "repo": "Book", "what": "Publish (internal)", "state": "building", "run_id": 1, "position": 1}
        q2 = {"ticket": "0000000002000-2", "repo": "Lapi", "what": "Publish (alpha)", "state": "waiting", "run_id": 2, "position": 2}
        c = S.coordinator([rel(1), rel(2)], [q1, q2])
        self.assertEqual(c["requests"], [])
        S.coordinator([rel(1), rel(2)], [q1, q2])      # nothing new: no repeated lines
        log = [x["text"] for x in reversed(c["log"])]
        self.assertIn("Starting Book: Publish (internal). 1 waiting.", log)
        self.assertIn("Lapi: Publish (alpha) joined the queue at #2, behind Book.", log)
        # Book's build ends -> uploading; Lapi starts
        c = S.coordinator([rel(1, rel_stage=4), rel(2)], [{**q2, "state": "building", "position": 1}])
        self.assertEqual([x["repo"] for x in c["finishing"]], ["Book"])
        self.assertIn("Book: build finished, sending it to Google Play. Next: Lapi.", [x["text"] for x in c["log"]])
        # Book released, Lapi cancelled from the dashboard
        S._coord["cancelled"].add(q2["ticket"])
        c = S.coordinator([rel(1, "completed", conclusion="success", track="internal", version_code=154),
                           rel(2, "completed", conclusion="cancelled")], [])
        out = {d["repo"]: d["outcome"] for d in c["done"]}
        self.assertEqual(out, {"Book": "ok", "Lapi": "cancelled"})
        self.assertEqual(len(c["done"]), 2)      # the cancelled run is not listed twice
        self.assertIn("Book: Released to internal, versionCode 154.", [x["text"] for x in c["log"]])
        texts = [x["text"] for x in S._coord["log"]]
        self.assertEqual(len(texts), len(set(texts)))

    def test_failed_release_is_red_not_done(self):
        t = {"lane": "release", "id": 9, "repo": "Book", "workflow": "Publish to Google Play", "status": "completed", "conclusion": "cancelled",
             "error": "Failed at: Build the signed AAB (Flutter)", "created_at": "2026-12-03T16:00:00Z"}
        c = S.coordinator([t], [])
        self.assertEqual(c["done"][0]["outcome"], "failed")


class Installer(unittest.TestCase):
    def test_crlf_checkout_still_installs_lf(self):
        import base64, re as _re
        src = open(os.path.join(HERE, "..", "app", "server.py")).read()
        script = _re.search(r"INSTALL_QUEUE_SCRIPT = r\'\'\'(.*?)\'\'\'", src, _re.S).group(1)
        t = tempfile.mkdtemp()
        crlf = os.path.join(t, "build-queue.sh")
        with open(TOOL, "rb") as f, open(crlf, "wb") as g:
            g.write(f.read().replace(b"\n", b"\r\n"))
        sent = {}
        S.QUEUE_TOOL = crlf
        S.run = lambda args, timeout=30, text=True: (sent.update(args=args) or (0, ""))
        S.install_queue_tool()
        b64 = sent["args"][sent["args"].index("q") + 2]
        self.assertNotIn(b"\r", base64.b64decode(b64))
        script = script.replace("/home/* /root", t + "/nohome")
        r = subprocess.run(["bash", "-c", script, "q", t + "/q", b64, "x"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(b"\r", open(t + "/q/queue.sh", "rb").read())


if __name__ == "__main__":
    unittest.main(verbosity=2)

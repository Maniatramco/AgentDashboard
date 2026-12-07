"""PC self-update (app/autoupdate.py): dashboard swap with backup, agent rebuild, idle rules. No network, no Windows.
Run: python3 tests/autoupdate_test.py
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import server as S  # noqa: E402
sys.modules.setdefault("server", S)
import autoupdate as U  # noqa: E402


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.here = os.path.join(self.root, "dashboard")
        os.makedirs(self.here)
        for n, t in (("server.py", "old"), ("settings.json", "{\"mine\": 1}")):
            with open(os.path.join(self.here, n), "w") as f:
                f.write(t)
        U.HERE, U.ROOT, U.MARK, U.LOG = self.here, self.root, os.path.join(self.here, "deployed.txt"), os.path.join(self.here, "u.log")
        self.restarted = []
        U.restart_self = lambda: self.restarted.append(1)
        U.imports_ok = lambda d: (True, "")
        self.sha = "b" * 40
        U.main_sha = lambda repo, tok: self.sha

        def fetch(sha, tok):
            top = os.path.join(tempfile.mkdtemp(), "Maniatramco-AgentDashboard-x")
            os.makedirs(os.path.join(top, "app"))
            os.makedirs(os.path.join(top, "pc"))
            with open(os.path.join(top, "app", "server.py"), "w") as f:
                f.write("new")
            with open(os.path.join(top, "pc", "pc_agent.py"), "w") as f:
                f.write("agent new")
            return top
        U.fetch_dashboard = fetch

    def read(self, n):
        with open(os.path.join(self.here, n)) as f:
            return f.read()

    def test_first_run_only_records(self):
        self.assertIsNone(U.update_dashboard("t"))
        self.assertEqual(self.read("deployed.txt"), self.sha)
        self.assertEqual(self.read("server.py"), "old")
        self.assertEqual(self.restarted, [])

    def test_new_main_swaps_with_backup_and_keeps_local_files(self):
        with open(U.MARK, "w") as f:
            f.write("a" * 40)
        U.update_dashboard("t")
        self.assertEqual(self.read("server.py"), "new")
        self.assertEqual(self.read("pc_agent.py"), "agent new")
        self.assertEqual(self.read("settings.json"), "{\"mine\": 1}")     # not in the repo: kept
        self.assertEqual(self.read("deployed.txt"), self.sha)
        backups = [d for d in os.listdir(self.root) if d.startswith("dashboard-backup-")]
        self.assertEqual(len(backups), 1)
        with open(os.path.join(self.root, backups[0], "server.py")) as f:
            self.assertEqual(f.read(), "old")
        self.assertEqual(self.restarted, [1])

    def test_broken_new_version_is_not_installed(self):
        with open(U.MARK, "w") as f:
            f.write("a" * 40)
        U.imports_ok = lambda d: (False, "SyntaxError")
        msg = U.update_dashboard("t")
        self.assertIn("does not start", msg)
        self.assertEqual(self.read("server.py"), "old")
        self.assertEqual(self.restarted, [])


class Idle(unittest.TestCase):
    def test_waits_for_queue_gate_and_claude(self):
        import gate
        import agent
        S.probe_pc = lambda: ({"queue": set()}, True)
        gate.state["current"], agent.state["current"] = None, None
        self.assertTrue(U.idle())
        S.probe_pc = lambda: ({"queue": {"0000000001000-1.json {}"}}, True)
        self.assertFalse(U.idle())
        S.probe_pc = lambda: ({"queue": set()}, True)
        gate.state["current"] = {"repo": "Book"}
        self.assertFalse(U.idle())
        gate.state["current"] = None
        agent.state["current"] = {"repo": "Book"}
        self.assertFalse(U.idle())
        agent.state["current"] = None


class Agent(unittest.TestCase):
    def test_up_to_date_does_nothing(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, ".git"))
        U.AGENT_DIR = d
        U.main_sha = lambda repo, tok: "c" * 40
        calls = []
        U.git = lambda args, tok, timeout=300: (calls.append(args) or (0, "c" * 40))
        self.assertIsNone(U.update_agent("t"))
        self.assertEqual(calls, [["rev-parse", "HEAD"]])
        shutil.rmtree(d)

    def test_failed_build_keeps_running_version(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, ".git"))
        U.AGENT_DIR, U.AGENT_EXE = d, os.path.join(d, "target", "release", "workshop-agent.exe")
        U.main_sha = lambda repo, tok: "d" * 40
        U.git = lambda args, tok, timeout=300: (0, "e" * 40)
        U.cargo = lambda: "false"
        stopped = []
        U.stop_agent = lambda: stopped.append(1)
        msg = U.update_agent("t")
        self.assertIn("build failed, kept the running version", msg)
        self.assertEqual(stopped, [])


class Updates(unittest.TestCase):
    """What the app's Check for updates shows, and Update now."""
    def setUp(self):
        self.saved = {k: getattr(U, k) for k in ("agent_have", "dashboard_have", "main_sha", "busy_reason", "whats_new", "recent")}
        self.saved_tok = S.token_cached
        S.token_cached = lambda: "tok"
        U.agent_have = lambda tok: "a" * 40
        U.dashboard_have = lambda: "d" * 40
        U.main_sha = lambda repo, tok: ("b" * 40) if repo == U.AGENT_REPO else ("d" * 40)
        U.whats_new = lambda repo, have, want, tok: ["Add a Runners screen"] if have != want else []
        U.busy_reason = lambda: None
        U.recent = lambda repo, have, tok: [{"sha": have[:7], "date": "2026-12-06T10:00:00Z", "title": "Running commit"}]
        U.state["requested"] = None
        U.kick.clear()

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(U, k, v)
        S.token_cached = self.saved_tok
        U.state["requested"] = None
        U.kick.clear()

    def test_status_shows_what_is_new(self):
        st = U.status()
        self.assertTrue(st["available"])
        agent, dash = st["parts"]
        self.assertEqual((agent["running"], agent["latest"], agent["update"]), ("aaaaaaa", "bbbbbbb", True))
        self.assertEqual(agent["new"], ["Add a Runners screen"])
        self.assertFalse(dash["update"])
        self.assertEqual(dash["new"], [])
        self.assertEqual(agent["recent"][0]["sha"], "aaaaaaa")   # About screen: what the PC really runs, with dates

    def test_recent_reads_the_running_commit_history(self):
        U.recent = self.saved["recent"]
        seen = []
        saved_get = S.gh_get
        S.gh_get = lambda path, tok: seen.append(path) or [
            {"sha": "c" * 40, "commit": {"committer": {"date": "2026-12-05T09:00:00Z"}, "message": "Add About\n\nbody"}}]
        try:
            out = U.recent("Maniatramco/workshop-agent", "c" * 40, "tok")
        finally:
            S.gh_get = saved_get
        self.assertEqual(out, [{"sha": "ccccccc", "date": "2026-12-05T09:00:00Z", "title": "Add About"}])
        self.assertIn("sha=" + "c" * 40, seen[0])
        self.assertEqual(U.recent("x/y", "", "tok"), [])

    def test_update_now_wakes_the_loop_and_says_why_it_waits(self):
        self.assertIn("now", U.update_now())
        self.assertTrue(U.kick.is_set())
        self.assertTrue(U.status()["requested"])
        U.busy_reason = lambda: "Claude is working on a task"
        self.assertIn("Claude is working on a task", U.update_now())


if __name__ == "__main__":
    unittest.main(verbosity=2)

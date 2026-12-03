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


class RemoteControl(unittest.TestCase):
    def setUp(self):
        self.spawned = []
        U.claude_exe = lambda: "claude.exe"
        U.time.sleep = lambda s: None
        U.rc.update(fails=0, next=0)
        U.RC_LOG = os.path.join(tempfile.mkdtemp(), "rc")

    def fake(self, alive):
        class P:
            returncode = None if alive else 1
            def poll(self):
                return self.returncode
        def spawn(args, cwd, out=None):
            self.spawned.append((args, cwd))
            return P()
        U.spawn = spawn

    def test_starts_one_when_none_runs(self):
        self.fake(True)
        U.rc_running = lambda: False
        self.assertIn("started", U.ensure_remote_control())
        self.assertEqual(self.spawned, [(["claude.exe", "remote-control", "--name", "workshop-pc"], U.ROOT)])
        U.rc_running = lambda: True
        self.assertIsNone(U.ensure_remote_control())
        self.assertEqual(len(self.spawned), 1)

    def test_backs_off_after_three_quick_failures(self):
        self.fake(False)
        U.rc_running = lambda: False
        for _ in range(3):
            self.assertIn("stopped at once", U.ensure_remote_control())
        self.assertIsNone(U.ensure_remote_control())      # waits an hour now
        self.assertEqual(len(self.spawned), 3)

    def test_no_claude_cli_does_nothing(self):
        self.fake(True)
        U.claude_exe = lambda: None
        self.assertIsNone(U.ensure_remote_control())
        self.assertEqual(self.spawned, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

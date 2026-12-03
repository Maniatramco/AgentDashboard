"""Unit tests for the merge gate (app/gate.py) and the merge checks in app/server.py.
No network and no WSL: GitHub calls and the WSL runner are replaced with fakes.
Run: python3 tests/gate_test.py
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import server as S  # noqa: E402
import gate  # noqa: E402


class FakeGitHub:
    def __init__(self):
        self.sent = []
        self.statuses = {}     # sha -> list of status dicts, newest first
        self.pulls = {}
        self.behind = 0

    def get(self, path, token, accept=None):
        if "/status?" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            return {"statuses": self.statuses.get(sha, [])}
        if "/check-runs" in path:
            return {"check_runs": []}
        if "/compare/" in path:
            return {"behind_by": self.behind}
        if "/pulls/" in path:
            return self.pulls[int(path.rsplit("/", 1)[1])]
        raise AssertionError("unexpected GET " + path)

    def send(self, method, path, token, body=None):
        self.sent.append((method, path, body))
        if path.endswith("/statuses/" + path.rsplit("/", 1)[1]) and method == "POST":
            sha = path.rsplit("/", 1)[1]
            self.statuses.setdefault(sha, []).insert(0, {"context": body["context"], "state": body["state"],
                                                         "description": body["description"]})
            return 201, {}
        if path.endswith("/merge"):
            return 200, {"merged": True}
        if path.endswith("/update-branch"):
            return 202, {}
        if "/git/refs/heads/" in path:
            return 204, {}
        return 200, {}


def pr(sha="abc123", state="open"):
    return {"number": 7, "state": state, "merged": False, "draft": False, "mergeable": True,
            "mergeable_state": "clean", "head": {"sha": sha, "ref": "fix", "repo": {"full_name": "Maniatramco/little-kitchen"}},
            "base": {"ref": "main", "sha": "base1"}}


class GateTests(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        S.gh_get, S.gh_send = self.gh.get, self.gh.send
        S.token_cached = lambda: "t"
        gate.LOG_DIR = "/tmp/gate-test-logs"

    def test_parse_verdict_structured(self):
        out = json.dumps({"type": "result", "structured_output": {"verdict": "pass", "summary": "ok", "issues": []}})
        self.assertEqual(gate.parse_verdict("noise\n" + out)["verdict"], "pass")

    def test_parse_verdict_in_text(self):
        out = json.dumps({"type": "result", "result": 'Here: {"verdict": "block", "summary": "x", "issues": []}'})
        self.assertEqual(gate.parse_verdict(out)["verdict"], "block")

    def test_parse_verdict_missing_is_none(self):
        self.assertIsNone(gate.parse_verdict('{"type":"result","result":"I think it is fine"}'))
        self.assertIsNone(gate.parse_verdict("Error: not logged in"))

    def run_gate(self, ci_code, ci_out, ai_out, ai_code=0):
        calls = []

        def fake_wsl(script, args, env, timeout, stdin=b""):
            calls.append(script is gate.CI_SCRIPT)
            return (ci_code, ci_out) if script is gate.CI_SCRIPT else (ai_code, ai_out)
        gate.wsl = fake_wsl
        gate.check_commit("little-kitchen", "abc123", "pr", "main", "t")
        return {s["context"]: s for s in reversed(self.gh.statuses["abc123"])}, calls

    def test_all_green(self):
        v = json.dumps({"structured_output": {"verdict": "pass", "summary": "Looks right", "issues": []}})
        st, _ = self.run_gate(0, "::step:: npm run build\n::done::", v)
        self.assertEqual(st["ci-ok"]["state"], "success")
        self.assertEqual(st["ai-review"]["state"], "success")
        self.assertEqual(S.checks_summary("little-kitchen", "abc123", "t")[0], "passing")
        self.gh.pulls[7] = pr()
        self.assertIsNone(S.merge_block_reason(pr(), "passing"))

    def test_build_failure_skips_review_and_blocks(self):
        st, calls = self.run_gate(34, "::step:: npm ci\n::step:: npm run build\nerror TS2304", "")
        self.assertEqual(st["ci-ok"]["state"], "failure")
        self.assertIn("npm run build", st["ci-ok"]["description"])
        self.assertEqual(st["ai-review"]["state"], "error")
        self.assertEqual(calls, [True])          # Claude never ran
        self.assertEqual(S.checks_summary("little-kitchen", "abc123", "t")[0], "failing")

    def test_protected_files(self):
        st, _ = self.run_gate(10, "Changed protected files:\nandroid/app/upload.jks", "")
        self.assertIn("protected", st["ci-ok"]["description"])

    def test_high_issue_blocks_even_if_verdict_pass(self):
        v = json.dumps({"structured_output": {"verdict": "pass", "summary": "s", "issues": [
            {"severity": "high", "file": "src/cart.ts", "problem": "Total ignores quantity"}]}})
        st, _ = self.run_gate(0, "::done::", v)
        self.assertEqual(st["ai-review"]["state"], "failure")
        self.assertIn("src/cart.ts", st["ai-review"]["description"])

    def test_no_verdict_blocks(self):
        st, _ = self.run_gate(0, "::done::", "garbage")
        self.assertEqual(st["ai-review"]["state"], "error")

    def test_no_token(self):
        st, _ = self.run_gate(0, "::done::", "NO_CLAUDE_TOKEN", 60)
        self.assertIn("not set up", st["ai-review"]["description"])

    def test_unchecked_commit_blocks_merge(self):
        cstate, items = S.checks_summary("little-kitchen", "new999", "t")
        self.assertEqual(cstate, "running")
        self.assertEqual({i["name"] for i in items}, {"ci-ok", "ai-review"})
        self.gh.pulls[7] = pr("new999")
        code, res = S.act({"repo": "little-kitchen", "number": 7, "action": "merge"})
        self.assertEqual(code, 409)
        self.assertFalse(any(p.endswith("/merge") for _, p, _ in self.gh.sent))

    def _green(self, sha):
        for c in ("ci-ok", "ai-review"):
            self.gh.statuses.setdefault(sha, []).insert(0, {"context": c, "state": "success", "description": ""})

    def test_merge_pins_sha(self):
        self._green("abc123")
        self.gh.pulls[7] = pr()
        code, res = S.act({"repo": "little-kitchen", "number": 7, "action": "merge"})
        self.assertEqual(code, 200, res)
        merge = [b for m, p, b in self.gh.sent if p.endswith("/merge")][0]
        self.assertEqual(merge["sha"], "abc123")

    def test_behind_main_updates_branch_instead_of_merging(self):
        self._green("abc123")
        self.gh.pulls[7] = pr()
        self.gh.behind = 2
        code, res = S.act({"repo": "little-kitchen", "number": 7, "action": "merge"})
        self.assertEqual(code, 409)
        self.assertIn("updated", res["message"])
        self.assertTrue(any(p.endswith("/update-branch") for _, p, _ in self.gh.sent))
        self.assertFalse(any(p.endswith("/merge") for _, p, _ in self.gh.sent))

    def test_needs_check(self):
        self.assertTrue(gate.needs_check("little-kitchen", "zzz", "pr", "t", set()))
        self._green("abc123")
        self.assertFalse(gate.needs_check("little-kitchen", "abc123", "pr", "t", set()))
        self.gh.statuses["p1"] = [{"context": "ci-ok", "state": "pending"}, {"context": "ai-review", "state": "pending"}]
        self.assertTrue(gate.needs_check("little-kitchen", "p1", "pr", "t", set()))      # stale after restart
        self.assertFalse(gate.needs_check("little-kitchen", "p1", "pr", "t", {"p1"}))    # running now

    def test_env_problem_is_error_and_retried(self):
        st, _ = self.run_gate(36, "::step:: gradle assembleDebug\nERROR: JAVA_HOME is not set", "")
        self.assertEqual(st["ci-ok"]["state"], "error")
        self.assertIn("not the PR's fault", st["ci-ok"]["description"])
        self.assertTrue(gate.needs_check("little-kitchen", "abc123", "pr", "t", set()))     # next start retries
        self.assertFalse(gate.needs_check("little-kitchen", "abc123", "pr", "t", {"abc123"}))

    def test_failure_before_any_step_is_pc_problem(self):
        st, _ = self.run_gate(1, "wsl: The Windows Subsystem for Linux instance has terminated.", "")
        self.assertEqual(st["ci-ok"]["state"], "error")
        self.assertIn("PC problem before the check started", st["ci-ok"]["description"])
        self.assertTrue(gate.needs_check("little-kitchen", "abc123", "pr", "t", set()))

    def test_real_failure_not_retried(self):
        self.run_gate(34, "::step:: npm run build\nerror TS2304", "")
        self.assertFalse(gate.needs_check("little-kitchen", "abc123", "pr", "t", set()))

    def test_recheck_action(self):
        self.run_gate(34, "::step:: npm run build\nerror TS2304", "")
        self.gh.pulls[7] = pr()
        code, res = S.act({"repo": "little-kitchen", "number": 7, "action": "recheck"})
        self.assertEqual(code, 200)
        self.assertEqual(S.checks_summary("little-kitchen", "abc123", "t")[0], "running")
        self.assertTrue(gate.needs_check("little-kitchen", "abc123", "pr", "t", {"abc123"}))  # even if checked before

    def test_token_not_on_command_line(self):
        self.assertNotIn("-c \"http.extraHeader", gate.CI_SCRIPT)
        self.assertIn("GIT_CONFIG_VALUE_1", gate.CI_SCRIPT)


if __name__ == "__main__":
    unittest.main(verbosity=2)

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
import tempfile  # noqa: E402

S.MERGE_FILE = os.path.join(tempfile.mkdtemp(), "merge_queue.json")   # never the real queue


ME = {"login": "Maniatramco"}   # statuses the PC and the dashboard post


class FakeGitHub:
    def __init__(self):
        self.sent = []
        self.statuses = {}     # sha -> list of status dicts, newest first
        self.pulls = {}
        self.behind = 0
        self.files = {7: [{"filename": "README.md", "status": "modified"}]}
        self.comments = {}
        self.raw = {}
        self.runs = {}         # sha -> workflow runs
        self.commits = {}      # sha -> commit (parents, files)

    def get(self, path, token, accept=None):
        if "/pulls/" in path and "/files" in path:
            n = int(path.split("/pulls/")[1].split("/")[0])
            return self.files.get(n, []) if "page=1" in path else []
        if path.endswith("/pulls") and "/commits/" in path:
            return [{"number": 7}]
        if "/issues/" in path and "/comments" in path:
            return self.comments.get(int(path.split("/issues/")[1].split("/")[0]), [])
        if "/statuses?" in path or "/status?" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            return self.statuses.get(sha, []) if "/statuses?" in path else {"statuses": self.statuses.get(sha, [])}
        if "/check-runs" in path:
            return {"check_runs": []}
        if "/actions/runs" in path:
            return {"workflow_runs": self.runs.get(path.split("head_sha=")[1].split("&")[0], [])}
        if "/commits/" in path and path.rsplit("/", 1)[1] in self.commits:
            return self.commits[path.rsplit("/", 1)[1]]
        if "/commits/" in path and "/" not in path.split("/commits/")[1]:
            return {"parents": [{"sha": "root"}], "files": [{"filename": "README.md"}]}
        if "/compare/" in path:
            return {"behind_by": self.behind}
        if "/pulls/" in path:
            return self.pulls.get(int(path.rsplit("/", 1)[1]), pr())
        raise AssertionError("unexpected GET " + path)

    def send(self, method, path, token, body=None):
        self.sent.append((method, path, body))
        if path.endswith("/statuses/" + path.rsplit("/", 1)[1]) and method == "POST":
            sha = path.rsplit("/", 1)[1]
            self.statuses.setdefault(sha, []).insert(0, {"context": body["context"], "state": body["state"],
                                                         "description": body["description"],
                                                         "creator": {"login": "Maniatramco"}})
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
        gate.fetch_raw = lambda repo, path, ref, token: self.gh.raw[path]
        gate.retry_after.clear()
        open(S.MERGE_FILE, "w").write("{}")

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
        self.assertEqual({i["name"] for i in items}, {"ci-ok", "ai-review", "screenshots"})
        self.gh.pulls[7] = pr("new999")
        code, res = S.act({"repo": "little-kitchen", "number": 7, "action": "merge"})
        self.assertEqual(code, 202)                     # kept: it merges when the checks pass
        self.assertTrue(res["queued"])
        self.assertFalse(any(p.endswith("/merge") for _, p, _ in self.gh.sent))
        self.assertEqual(S.merge_queue_view("little-kitchen", 7)["state"], "checking")

    def _green(self, sha):
        for c in ("ci-ok", "ai-review", "screenshots"):
            self.gh.statuses.setdefault(sha, []).insert(0, {"context": c, "state": "success", "description": "", "creator": ME})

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
        self.assertEqual(code, 202)
        self.assertIn("up to date with main", res["message"])
        self.assertTrue(any(p.endswith("/update-branch") for _, p, _ in self.gh.sent))
        self.assertFalse(any(p.endswith("/merge") for _, p, _ in self.gh.sent))

    # ---- merge when the checks pass
    def _press(self, n=7):
        return S.act({"repo": "little-kitchen", "number": n, "action": "merge"})

    def _merged(self):
        return [b for m, p, b in self.gh.sent if p.endswith("/merge")]

    def test_queued_merge_goes_through_after_the_update_passes(self):
        self._green("abc123")
        self.gh.pulls[7] = pr()
        self.gh.behind = 1
        self.assertEqual(self._press()[0], 202)
        # GitHub made the update commit: its parents are the pressed commit and main
        self.gh.pulls[7] = pr("upd1")
        self.gh.commits["upd1"] = {"parents": [{"sha": "abc123"}, {"sha": "main1"}]}
        self.gh.behind = 0
        real, S.on_main_history = S.on_main_history, lambda repo, sha, token: sha == "main1"
        try:
            S.merge_queue_run()
            self.assertEqual(S.merge_queue_view("little-kitchen", 7)["state"], "checking")   # gate not done yet
            self.assertEqual(self._merged(), [])
            self._green("upd1")
            S.merge_queue_run()
        finally:
            S.on_main_history = real
        self.assertEqual([b["sha"] for b in self._merged()], ["upd1"])                 # exactly the checked commit
        v = S.merge_queue_view("little-kitchen", 7)
        self.assertEqual((v["state"], v["done"]), ("merged", True))

    def test_new_push_after_the_tap_stops_it(self):
        self.gh.pulls[7] = pr("abc123")
        self._press()
        self.gh.pulls[7] = pr("someone2")
        self.gh.commits["someone2"] = {"parents": [{"sha": "abc123"}]}
        self._green("someone2")
        S.merge_queue_run()
        self.assertEqual(S.merge_queue_view("little-kitchen", 7)["state"], "stopped")
        self.assertEqual(self._merged(), [])

    def test_failing_gate_after_the_tap_stops_it(self):
        self.gh.pulls[7] = pr()
        self._press()
        self.gh.statuses["abc123"] = [{"context": "ci-ok", "state": "failure", "description": "", "creator": ME}]
        S.merge_queue_run()
        v = S.merge_queue_view("little-kitchen", 7)
        self.assertEqual(v["state"], "stopped")
        self.assertIn("problems", v["note"])
        self.assertEqual(self._merged(), [])

    def test_one_pr_per_app_at_a_time(self):
        p8 = pr()
        p8["number"], p8["head"] = 8, dict(p8["head"], sha="eee8")
        self.gh.pulls[7], self.gh.pulls[8] = pr(), p8
        self._press(7)
        self._press(8)
        self.assertEqual(S.merge_queue_view("little-kitchen", 8)["state"], "waiting")
        self._green("abc123")
        S.merge_queue_run()
        self.assertEqual(S.merge_queue_view("little-kitchen", 7)["state"], "merged")
        self.assertEqual(S.merge_queue_view("little-kitchen", 8)["state"], "checking")   # its turn now

    def test_cancel(self):
        self.gh.pulls[7] = pr()
        self._press()
        code, res = S.act({"repo": "little-kitchen", "number": 7, "action": "merge_cancel"})
        self.assertEqual(code, 200)
        self.assertIsNone(S.merge_queue_view("little-kitchen", 7))
        self._green("abc123")
        S.merge_queue_run()
        self.assertEqual(self._merged(), [])

    def test_failing_now_is_refused_not_queued(self):
        self.gh.statuses["abc123"] = [{"context": "ci-ok", "state": "failure", "description": "", "creator": ME}]
        self.gh.pulls[7] = pr()
        self.assertEqual(self._press()[0], 409)
        self.assertIsNone(S.merge_queue_view("little-kitchen", 7))

    def test_needs_check(self):
        self.assertTrue(gate.needs_check("little-kitchen", "zzz", "pr", "t", set()))
        self._green("abc123")
        self.assertFalse(gate.needs_check("little-kitchen", "abc123", "pr", "t", set()))
        self.gh.statuses["p1"] = [{"context": c, "state": "pending", "creator": ME} for c in ("ci-ok", "ai-review", "screenshots")]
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


def png(w=390, h=844, blank=False):
    """A real PNG: noisy pixels (a screen) or one colour (blank)."""
    import random
    import struct
    import zlib
    rnd = random.Random(1)
    rows = b"".join(b"\x00" + (bytes([255]) * (w * 3) if blank else bytes(rnd.randrange(256) for _ in range(w * 3)))
                    for _ in range(h))
    def chunk(k, d):
        return struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


GOOD, BLANK, GOOD2 = png(), png(blank=True), png(392)


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        S.gh_get, S.gh_send = self.gh.get, self.gh.send
        gate.fetch_raw = lambda repo, path, ref, token: self.gh.raw[path]
        gate.retry_after.clear()
        self.gh.pulls[7] = dict(pr(), body="Fixes #43\n\n| ![before](x/before.png?raw=true) | ![after](x/after.png?raw=true) |")

    def shots(self, files, raw=None):
        self.gh.files[7] = [{"filename": f, "status": "added"} for f in files]
        self.gh.raw.update(raw or {})
        return gate.run_shots("little-kitchen", 7, "abc123", "t")

    def test_png_checks(self):
        self.assertIsNone(gate.png_problem(GOOD))
        self.assertIn("blank", gate.png_problem(BLANK))
        self.assertIn("not a phone", gate.png_problem(png(100, 100)))
        self.assertEqual(gate.png_problem(b"<html>404</html>"), "not a PNG image")

    def test_no_ui_change_needs_no_screenshots(self):
        st, d = self.shots(["README.md", "src/__tests__/a.test.js", ".github/workflows/x.yml", "android/app/build.gradle"])
        self.assertEqual(st, "success")
        self.assertIn("No screen changes", d)

    def test_ui_change_without_screenshots_fails(self):
        st, d = self.shots(["src/App.jsx", "src/i18n.js"])
        self.assertEqual(st, "failure")
        self.assertIn("no screenshots", d)

    def test_good_screenshots_shown_in_pr_pass(self):
        b, a = ".github/pr-screenshots/issue-43/before.png", ".github/pr-screenshots/issue-43/after.png"
        st, d = self.shots(["src/App.jsx", b, a], {b: GOOD, a: GOOD2})
        self.assertEqual(st, "success", d)
        self.assertIn("2 screenshots checked (1 before)", d)

    def test_after_identical_to_before_passes_as_no_visible_change(self):
        b, a = ".github/pr-screenshots/issue-43/before.png", ".github/pr-screenshots/issue-43/after.png"
        st, d = self.shots(["src/App.jsx", b, a], {b: GOOD, a: GOOD})
        self.assertEqual(st, "success", d)
        self.assertIn("look the same as before", d)

    def test_identical_screenshots_must_still_be_shown(self):
        b, a = ".github/pr-screenshots/issue-43/home-before.png", ".github/pr-screenshots/issue-43/home-after.png"
        st, d = self.shots(["src/App.jsx", b, a], {b: GOOD, a: GOOD})
        self.assertEqual(st, "failure")
        self.assertIn("not shown", d)

    def test_blank_screenshot_fails(self):
        a = ".github/pr-screenshots/issue-43/after.png"
        st, d = self.shots(["src/styles.css", a], {a: BLANK})
        self.assertEqual(st, "failure")
        self.assertIn("blank", d)

    def test_screenshots_not_shown_in_pr_fail(self):
        a = ".github/pr-screenshots/issue-43/home.png"
        st, d = self.shots(["src/App.jsx", a], {a: GOOD})
        self.assertEqual(st, "failure")
        self.assertIn("not shown", d)

    def test_screenshot_shown_in_a_comment_counts(self):
        a = ".github/pr-screenshots/pr-7/home-after.png"
        self.gh.comments[7] = [{"body": "<!-- pr-screenshots -->\n![home after](x/home-after.png?raw=true)"}]
        st, _ = self.shots(["lib/main.dart", a], {a: GOOD})
        self.assertEqual(st, "success")

    def test_screenshots_block_merge(self):
        for c, v in (("ci-ok", "success"), ("ai-review", "success"), ("screenshots", "failure")):
            self.gh.statuses.setdefault("abc123", []).insert(0, {"context": c, "state": v, "description": "", "creator": ME})
        self.assertEqual(S.checks_summary("little-kitchen", "abc123", "t")[0], "failing")
        code, res = S.act({"repo": "little-kitchen", "number": 7, "action": "merge"})
        self.assertEqual(code, 409)
        self.assertIn("screenshots", res["message"])

    def test_old_commit_only_gets_the_screenshots_check(self):
        """PRs checked before this check existed get only the cheap screenshots check, not a rebuild."""
        for c in ("ci-ok", "ai-review"):
            self.gh.statuses.setdefault("abc123", []).insert(0, {"context": c, "state": "success", "description": "", "creator": ME})
        self.assertEqual(gate.needs_check("little-kitchen", "abc123", "pr", "t", set()), ("screenshots",))
        ran = []
        gate.wsl = lambda *a, **k: ran.append(1) or (0, "")
        gate.check_commit("little-kitchen", "abc123", "pr", "main", "t", 7, ("screenshots",))
        self.assertEqual(ran, [])                      # nothing ran in WSL
        self.assertEqual(S.checks_summary("little-kitchen", "abc123", "t")[0], "passing")


class FasterTests(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        S.gh_get, S.gh_send = self.gh.get, self.gh.send

    def _passed(self, sha, ci="success", ai="success"):
        self.gh.statuses[sha] = [{"context": "ci-ok", "state": ci, "description": "", "creator": ME},
                                 {"context": "ai-review", "state": ai, "description": "", "creator": ME}]

    def _commit(self, sha, files, parents=("good1",)):
        self.gh.commits[sha] = {"parents": [{"sha": p} for p in parents], "files": files}

    def test_screenshots_only_commit_takes_over_the_passed_result(self):
        self._passed("good1")
        self._commit("shot1", [{"filename": ".github/pr-screenshots/pr-7/home-after.png", "status": "added"}])
        self.assertEqual(gate.needs_check("little-kitchen", "shot1", "pr", "t", set()), ("screenshots",))
        have = gate.statuses("little-kitchen", "shot1", "t")
        self.assertEqual((have["ci-ok"][0], have["ai-review"][0]), ("success", "success"))
        self.assertIn("good1", have["ci-ok"][1])

    def test_nothing_is_taken_over_when_code_changed_or_the_parent_did_not_pass(self):
        shot = {"filename": ".github/pr-screenshots/pr-7/a.png", "status": "added"}
        cases = {
            "code": ([shot, {"filename": "src/app.js", "status": "modified"}], ("good1",)),
            "notimage": ([{"filename": ".github/pr-screenshots/pr-7/run.sh", "status": "added"}], ("good1",)),
            "moved": ([{"filename": ".github/pr-screenshots/pr-7/b.png", "previous_filename": "src/logo.png",
                        "status": "renamed"}], ("good1",)),
            "merge": ([shot], ("good1", "other")),
            "badparent": ([shot], ("bad1",)),
            "unchecked": ([shot], ("new1",)),
        }
        self._passed("good1")
        self._passed("bad1", ci="failure", ai="error")
        for sha, (files, parents) in cases.items():
            self._commit(sha, files, parents)
            self.assertEqual(gate.needs_check("little-kitchen", sha, "pr", "t", set()),
                             ("ci-ok", "ai-review", "screenshots"), sha)
            self.assertEqual(self.gh.statuses.get(sha, []), [], sha)

    def test_waits_for_a_running_screenshots_job_but_not_for_ever(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
        at = lambda mins: (now - timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        run = {"path": ".github/workflows/pr-screenshots.yml", "status": "in_progress", "created_at": at(3)}
        self.gh.runs["s1"] = [run]
        self.assertTrue(gate.shots_running("Lapi", "s1", "t", now))
        self.gh.runs["s1"] = [{**run, "status": "completed"}]
        self.assertFalse(gate.shots_running("Lapi", "s1", "t", now))
        self.gh.runs["s1"] = [{**run, "created_at": at(45)}]                       # stuck: check anyway
        self.assertFalse(gate.shots_running("Lapi", "s1", "t", now))
        self.gh.runs["s1"] = [{**run, "path": ".github/workflows/play-release.yml"}]
        self.assertFalse(gate.shots_running("Lapi", "s1", "t", now))


class LimitAndPlanTests(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        S.gh_get, S.gh_send = self.gh.get, self.gh.send
        gate.retry_after.clear()

    def test_limit_reset_parses_the_message(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 4, 17, 57, tzinfo=timezone.utc)
        t = gate.limit_reset("You've hit your 5-hour limit · resets 6:20pm (UTC)", now)
        self.assertEqual((t.day, t.hour, t.minute), (4, 18, 20))
        t = gate.limit_reset("Claude usage limit reached. resets 2am", now)
        self.assertEqual((t.day, t.hour), (5, 2))   # tomorrow
        self.assertIsNone(gate.limit_reset("Build failed: TS2304", now))
        self.assertEqual(gate.limit_reset("rate limit hit", now).hour, 18)   # unknown time: in an hour

    def test_review_limit_is_error_and_retried_after_reset(self):
        from datetime import datetime, timedelta, timezone
        gate.wsl = lambda script, args, env, timeout, stdin=b"": (
            (0, "::done::") if script is gate.CI_SCRIPT else (1, "You've hit your 5-hour limit · resets 6:20pm (UTC)"))
        gate.check_commit("little-kitchen", "abc123", "pr", "main", "t", 7)
        st = {s["context"]: s for s in reversed(self.gh.statuses["abc123"])}
        self.assertEqual(st["ai-review"]["state"], "error")
        self.assertIn("usage limit", st["ai-review"]["description"])
        self.assertEqual(gate.needs_check("little-kitchen", "abc123", "pr", "t", {"abc123"}), ())
        gate.retry_after["abc123"] = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.assertTrue(gate.needs_check("little-kitchen", "abc123", "pr", "t", {"abc123"}))

    def test_review_gets_the_approved_plan(self):
        self.gh.pulls[7] = dict(pr(), body="Fixes #43")
        self.gh.comments[43] = [{"body": "## Task plan (waiting for approval)\n**Changes**\n- old"},
                                {"body": "Looks good"},
                                {"body": "## Task plan v2 (waiting for approval)\n**Changes**\n- show build number"}]
        seen = {}

        def fake(script, args, env, timeout, stdin=b""):
            if script is gate.AI_SCRIPT:
                seen["prompt"] = stdin.decode()
                return 0, json.dumps({"structured_output": {"verdict": "pass", "summary": "ok", "issues": []}})
            return 0, "::done::"
        gate.wsl = fake
        gate.check_commit("little-kitchen", "abc123", "pr", "main", "t", 7)
        self.assertIn("show build number", seen["prompt"])
        self.assertNotIn("- old", seen["prompt"])
        self.assertIn("half done", seen["prompt"])
        self.assertEqual(gate.review_prompt(""), gate.REVIEW_PROMPT)


if __name__ == "__main__":
    unittest.main(verbosity=2)

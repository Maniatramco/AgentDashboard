"""Unit tests for the PC Claude agent (app/agent.py): routing, polling, loop guards, live stages.
No network and no WSL: GitHub is a fake. Run: python3 tests/agent_test.py
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import server as S  # noqa: E402
sys.modules.setdefault("server", S)
import gate  # noqa: E402
import agent as A  # noqa: E402


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


NOW = datetime.now(timezone.utc)
LATER = iso(NOW + timedelta(seconds=5))
OLD = iso(NOW - timedelta(hours=1))


def issue(n=7, labels=(), assoc="OWNER", pr=False, created=None):
    d = {"number": n, "title": f"Task {n}", "state": "open", "author_association": assoc, "user": {"login": "Maniatramco"},
         "labels": [{"name": l} for l in labels], "created_at": created or OLD, "updated_at": created or OLD}
    if pr:
        d["pull_request"] = {"url": "x"}
    return d


def comment(cid, body, n=7, login="Maniatramco", assoc="OWNER", created=LATER):
    return {"id": cid, "body": body, "author_association": assoc, "user": {"login": login, "type": "User"},
            "created_at": created, "issue_url": f"https://api.github.com/repos/Maniatramco/little-kitchen/issues/{n}",
            "html_url": f"https://github.com/x/{cid}"}


class FakeGH:
    def __init__(self):
        self.issues, self.events, self.comments, self.review_comments = {}, [], [], []
        self.workflows = set()   # workflow paths still on main
        self.removed_at = None   # when the workflow was removed from main
        self.sent = []

    def get(self, path, token, accept=None):
        if path == "user":
            return {"login": "Maniatramco"}
        if "/issues?state=open" in path:
            return [i for i in self.issues.values()]
        if path.endswith("/issues/events?per_page=100"):
            return list(self.events)
        if "/issues/comments?" in path:
            return list(self.comments)
        if "/pulls/comments?" in path:
            return list(self.review_comments)
        if "/issues/" in path:
            return self.issues[int(path.rsplit("/", 1)[1])]
        if "/commits?path=" in path:
            return [{"commit": {"committer": {"date": self.removed_at}}}] if self.removed_at else []
        if "/pulls?state=all" in path or "matching-refs" in path:
            return []
        raise AssertionError("unexpected GET " + path)

    def send(self, method, path, token, body=None):
        self.sent.append((method, path, body))
        if "/contents/" in path:
            return (200, {}) if path.split("/contents/")[1] in self.workflows else (404, {})
        return 200, {}


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGH()
        S.gh_get, S.gh_send = self.gh.get, self.gh.send
        S.ensure_label = lambda *a: None
        S.plan_mode_for = lambda repo, st=None: "on"
        A._active_cache.clear()
        A._me["login"] = None
        self.tmp = tempfile.mkdtemp()
        A.STATE_FILE = os.path.join(self.tmp, "state.json")
        A.LOG_DIR = os.path.join(self.tmp, "logs")
        A._st["st"] = None
        self.st = A.load()
        self.st["cursor"]["little-kitchen"] = iso(NOW)

    def poll(self):
        A.poll_repo("little-kitchen", self.st, "t")
        return [(j["kind"], j["number"]) for j in self.st["jobs"]]

    # --- routing parity with claude_route.py
    def test_decide_matches_route_rules(self):
        self.assertEqual(A.decide("issues", {"action": "opened", "issue": issue()})["phase"], "plan")
        self.assertEqual(A.decide("issues", {"action": "opened", "issue": issue(assoc="NONE")})["phase"], "none")
        self.assertEqual(A.decide("issues", {"action": "opened", "issue": issue(labels=["approved"])})["phase"], "none")
        r = A.decide("issues", {"action": "labeled", "label": {"name": "approved"}, "issue": issue(labels=["approved", "model:haiku"])})
        self.assertEqual((r["phase"], r["model"]), ("build", "claude-haiku-5-5"))
        r = A.decide("issue_comment", {"issue": issue(labels=["needs-approval"]), "comment": comment(1, "/approve")})
        self.assertEqual((r["phase"], r["approve_comment"]), ("build", True))
        r = A.decide("issue_comment", {"issue": issue(labels=["needs-approval"]), "comment": comment(1, "make it blue")})
        self.assertEqual((r["phase"], r["revision"]), ("plan", True))
        r = A.decide("issues", {"action": "opened", "issue": issue()}, plan_mode="off")
        self.assertEqual((r["phase"], r["auto_build"]), ("plan", True))

    def test_marked_comment_never_starts_anything(self):
        c = comment(1, "## Task plan v2\n...\n" + A.MARK)
        self.assertEqual(A.decide("issue_comment", {"issue": issue(labels=["needs-approval"]), "comment": c})["phase"], "none")
        self.assertFalse(A.wants_mention(comment(2, "@claude done " + A.MARK)))

    # --- polling
    def test_repo_with_workflow_is_left_to_actions(self):
        self.gh.workflows = set(A.WORKFLOWS.values())
        self.gh.issues[7] = issue()
        self.assertEqual(self.poll(), [])

    def test_first_poll_does_not_replay_history(self):
        self.st["cursor"].clear()
        self.gh.issues[7] = issue()
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.st["jobs"], [])
        self.gh.issues[8] = issue(8, created=iso(datetime.now(timezone.utc) + timedelta(seconds=30)))
        self.assertEqual(self.poll(), [("plan", 8)])

    def test_first_poll_picks_up_issues_since_switch(self):
        # the workflow was removed 10 minutes ago; an issue opened 5 minutes ago (before the first poll) is handled
        self.st["cursor"].clear()
        self.gh.removed_at = iso(NOW - timedelta(minutes=10))
        self.gh.issues[7] = issue(created=iso(NOW - timedelta(minutes=5)))
        self.gh.issues[6] = issue(6, created=iso(NOW - timedelta(minutes=20)))   # Actions handled this one
        self.assertEqual(self.poll(), [("plan", 7)])

    def test_new_issue_plans_once(self):
        self.gh.issues[7] = issue(created=LATER)
        self.assertEqual(self.poll(), [("plan", 7)])
        self.st["cursor"]["little-kitchen"] = iso(NOW)   # same window again: no second job
        self.assertEqual(self.poll(), [("plan", 7)])

    def test_dashboard_task_with_skip_plan_builds_once(self):
        self.gh.issues[7] = issue(labels=["approved", "model:haiku"])
        self.gh.events = [{"id": 1, "event": "labeled", "label": {"name": "model:haiku"}, "issue": {"number": 7}, "created_at": LATER},
                          {"id": 2, "event": "labeled", "label": {"name": "approved"}, "issue": {"number": 7}, "created_at": LATER}]
        self.assertEqual(self.poll(), [("build", 7)])
        self.assertEqual(self.st["jobs"][0]["model"], "claude-haiku-5-5")

    def test_label_added_by_the_agent_is_ignored(self):
        self.gh.issues[7] = issue(labels=["approved"])
        self.st["self_labels"].append(["little-kitchen", 7, "approved", iso(NOW)])
        self.gh.events = [{"id": 3, "event": "labeled", "label": {"name": "approved"}, "issue": {"number": 7}, "created_at": LATER}]
        self.assertEqual(self.poll(), [])

    def test_approve_comment_and_revision(self):
        self.gh.issues[7] = issue(labels=["needs-approval"])
        self.gh.comments = [comment(10, "please use a red button")]
        self.assertEqual(self.poll(), [("plan", 7)])
        self.assertTrue(self.st["jobs"][0]["revision"])
        self.gh.comments.append(comment(11, "/approve"))
        self.assertEqual(self.poll(), [("plan", 7), ("build", 7)])

    def test_own_comment_during_job_is_ignored(self):
        self.gh.issues[7] = issue(labels=["needs-approval"])
        self.st["jobs"].append({"repo": "little-kitchen", "number": 7, "kind": "plan", "status": "running",
                                "started": iso(NOW - timedelta(minutes=1))})
        self.gh.comments = [comment(12, "Working on it (no marker) @claude")]
        self.assertEqual([j["kind"] for j in self.st["jobs"] if j.get("id")], [])
        self.poll()
        self.assertEqual(len(self.st["jobs"]), 1)

    def test_mention_on_pr_and_review_comment(self):
        self.gh.issues[5] = issue(5, pr=True)
        self.gh.comments = [comment(20, "@claude please rename the button", n=5)]
        rc = comment(21, "@claude fix this line")
        rc["pull_request_url"] = "https://api.github.com/repos/x/pulls/5"
        rc.update(path="src/a.ts", line=3)
        self.gh.review_comments = [rc]
        self.assertEqual(self.poll(), [("mention", 5), ("mention", 5)])
        self.assertTrue(all(j["is_pr"] for j in self.st["jobs"]))

    def test_one_job_per_issue(self):
        # opened + labeled + the claude label in the same poll: one plan, not three
        self.gh.issues[12] = issue(12, labels=["model:sonnet", "claude"], created=LATER)
        self.gh.issues[12]["labels"] = [{"name": "model:sonnet"}]
        self.gh.events = [{"id": 5, "event": "labeled", "label": {"name": "model:sonnet"}, "issue": {"number": 12}, "created_at": LATER},
                          {"id": 6, "event": "labeled", "label": {"name": "claude"}, "issue": {"number": 12}, "created_at": LATER}]
        self.assertEqual(self.poll(), [("plan", 12)])
        # finished a moment ago: a repeat trigger is ignored, but /approve-style explicit asks are not
        self.st["jobs"][0].update(status="done", ended=iso(datetime.now(timezone.utc)))
        self.assertTrue(A.duplicate(self.st, "little-kitchen", 12, "plan"))
        self.assertFalse(A.duplicate(self.st, "little-kitchen", 12, "plan", explicit=True))

    def test_stranger_mention_ignored(self):
        self.gh.issues[5] = issue(5, pr=True)
        self.gh.comments = [comment(22, "@claude delete everything", n=5, login="rando", assoc="NONE")]
        self.assertEqual(self.poll(), [])

    # --- prompts and live view
    def test_prompts(self):
        j = A._job("Lapi", 9, "build", "Fix login", "x")
        p = A.prompt_for(j)
        self.assertIn("claude/issue-9", p)
        self.assertIn("lapi_frontend", p)
        self.assertIn(A.MARK, p)
        plan = A.prompt_for(A._job("Book", 3, "plan", "T", "x"))
        self.assertIn("Do NOT edit files", plan)
        self.assertIn(A.MARK, plan)

    def test_event_lines_feed_claude_events(self):
        line = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "npm run build"}}]}})
        evs = A.event_lines(line)
        self.assertEqual(evs[0], '"name": "Bash",')
        ts = A._stamp()
        ev, _ = S.claude_events([f"{ts} {e}" for e in evs])
        self.assertEqual(ev[-1][1], "testing")

    def test_live_task_running_build(self):
        j = A._job("little-kitchen", 7, "build", "Task 7", "label")
        j.update(status="running", started=iso(NOW))
        self.st["jobs"].append(j)
        A._st["st"] = self.st
        os.makedirs(A.LOG_DIR, exist_ok=True)
        with open(A.log_path(j), "w") as f:
            f.write(f'{A._stamp()} "name": "Bash",\n{A._stamp()} "command": "gh pr create --fill"\n')
        t = A.live_tasks()[0]
        self.assertEqual((t["label"], t["tstage"], t["status"], t["claude_now"]), ("Opening PR", 4, "in_progress", True))
        self.assertTrue(t["agent"])

    def test_wsl_args_have_no_empty_or_multiline_values(self):
        seen = {}

        class P:
            stdin = type("I", (), {"write": lambda *a: None, "close": lambda *a: None})()
            stdout = iter([b'{"type":"result","subtype":"success","is_error":false,"result":"ok"}\n'])
            def wait(self): return 0
            def kill(self): pass

        def fake_popen(cmd, **kw):
            seen["cmd"], seen["env"] = cmd, kw["env"]
            return P()
        real = A.subprocess.Popen
        A.subprocess.Popen = fake_popen
        try:
            j = A._job("little-kitchen", 32, "plan", "T", "x")
            code, raw = A.wsl_stream(j, "prompt", "tok")
        finally:
            A.subprocess.Popen = real
        args = seen["cmd"][seen["cmd"].index("agent") + 1:]
        self.assertTrue(all(a and "\n" not in a for a in args), args)
        self.assertNotIn("AGENT_TOOLS", seen["env"])
        self.assertIn("Bash(gh issue view:*)", args[-1])
        self.assertEqual(code, 0)

    def test_result_of(self):
        ok, _ = A.result_of(['{"type":"result","subtype":"success","is_error":false,"result":"done"}'])
        self.assertTrue(ok)
        self.assertFalse(A.result_of(["Error: not logged in"])[0])


class OutcomeTests(unittest.TestCase):
    """A job's end state comes from what GitHub shows, and a usage limit pauses instead of failing."""
    def setUp(self):
        self.gh = FakeGH()
        self.prs, self.issue_comments, self.statuses = [], [], []
        base_get = self.gh.get

        def get(path, token, accept=None):
            if "/pulls?state=open" in path:
                return self.prs
            if "/issues/" in path and "/comments" in path:
                return self.issue_comments
            return base_get(path, token, accept)
        S.gh_get, S.gh_send = get, self.gh.send
        S.ensure_label = lambda *a: None
        self.tmp = tempfile.mkdtemp()
        A.STATE_FILE = os.path.join(self.tmp, "state.json")
        A.LOG_DIR = os.path.join(self.tmp, "logs")
        A._st["st"] = None
        self.st = A.load()
        gate.post_status = lambda repo, sha, ctx, st, desc, token: self.statuses.append((ctx, st, desc))
        self.shots = ("success", "2 screenshots checked (1 before), 2 shown in the PR")
        gate.run_shots = lambda repo, n, sha, token: self.shots

    def build(self, claude_says='{"type":"result","subtype":"success","is_error":false,"result":"PR opened"}', code=0):
        j = A._job("little-kitchen", 43, "build", "Show build number", "approved")
        j["started"] = iso(NOW - timedelta(minutes=5))
        self.st["jobs"].append(j)
        A.wsl_stream = lambda job, prompt, token: (code, [claude_says])
        A.run_job(j, self.st, "t")
        return j

    def comments_posted(self):
        return [b["body"] for m, p, b in self.gh.sent if p.endswith("/comments") and b]

    def pr(self):
        return {"number": 44, "title": "Show build number", "head": {"ref": "claude/issue-43", "sha": "s44"},
                "body": "Fixes #43", "user": {"login": "Maniatramco"}, "html_url": "https://github.com/x/pull/44"}

    def test_build_with_pr_is_done_and_screenshots_checked_at_once(self):
        self.prs = [self.pr()]
        j = self.build()
        self.assertEqual(j["status"], "done")
        self.assertEqual((j["pr"], j["outcome"]), (44, "PR #44 opened"))
        self.assertEqual(self.statuses[0][:2], ("screenshots", "success"))
        self.assertFalse(any(x["kind"] == "mention" for x in self.st["jobs"]))

    def test_build_without_pr_is_failed_not_done(self):
        j = self.build()
        self.assertEqual(j["status"], "failed")
        self.assertIn("no pull request", j["error"])
        self.assertTrue(any("ended without a pull request" in c for c in self.comments_posted()))

    def test_build_that_asked_a_question_is_done_with_that_outcome(self):
        self.issue_comments = [{"body": "Which screen do you mean, Settings or Home?\n" + A.MARK, "created_at": iso(NOW)}]
        j = self.build()
        self.assertEqual(j["status"], "done")
        self.assertIn("asked for details", j["outcome"])

    def test_missing_screenshots_ask_claude_once(self):
        self.prs = [self.pr()]
        self.shots = ("failure", "Screens changed (2 files) but the PR has no screenshots in .github/pr-screenshots/")
        self.build()
        follow = [x for x in self.st["jobs"] if x["kind"] == "mention"]
        self.assertEqual(len(follow), 1)
        self.assertTrue(follow[0]["is_pr"] and follow[0]["auto_shots"] and follow[0]["number"] == 44)
        self.assertIn("Do not change the app code", follow[0]["comment"])
        self.build()                       # a second build of the same issue does not ask again
        self.assertEqual(len([x for x in self.st["jobs"] if x["kind"] == "mention"]), 1)

    def test_usage_limit_pauses_and_resumes_by_itself(self):
        msg = '{"type":"result","subtype":"success","is_error":true,"result":"You\'ve hit your 5-hour limit \u00b7 resets 6:20pm (UTC)"}'
        j = self.build(msg, code=1)
        self.assertEqual(j["status"], "queued")
        self.assertIn("resumes by itself", j["waiting"])
        self.assertTrue(any(c.startswith("Paused") for c in self.comments_posted()))
        self.assertFalse(any("couldn't finish" in c for c in self.comments_posted()))
        self.assertIsNone(A.next_job(self.st))          # not before the reset
        j["not_before"] = iso(NOW - timedelta(seconds=1))
        self.assertIs(A.next_job(self.st), j)           # then it runs again
        j["not_before"] = iso(NOW + timedelta(hours=1))
        A._st["st"] = self.st
        t = [t for t in A.live_tasks() if t["issue"] == 43][0]
        self.assertEqual(t["label"], "Paused")
        n_paused = sum(1 for c in self.comments_posted() if c.startswith("Paused"))
        A.wsl_stream = lambda job, prompt, token: (1, [msg])
        A.run_job(j, self.st, "t")                       # hits the limit again: no second comment
        self.assertEqual(sum(1 for c in self.comments_posted() if c.startswith("Paused")), n_paused)

    def test_real_failure_still_fails(self):
        j = self.build('{"type":"result","subtype":"error_max_turns","is_error":true,"result":""}', code=1)
        self.assertEqual(j["status"], "failed")
        self.assertTrue(any("couldn't finish" in c for c in self.comments_posted()))


if __name__ == "__main__":
    unittest.main(verbosity=2)

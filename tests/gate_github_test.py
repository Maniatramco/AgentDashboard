"""Tests for the merge gate on GitHub's machines: which statuses the dashboard believes (server.gate_status_ok),
the GitHub side of the gate (gate.github_side, place_gate, pc_backup_needed, recheck).
No network: GitHub is a fake. Run: python3 tests/gate_github_test.py
"""
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import server as S  # noqa: E402
import gate  # noqa: E402

REPO, SHA, MAIN_OLD, BRANCH_TIP = "little-kitchen", "a1b2c3d4e5f6", "main0001", "evil0001"
RUN_URL = f"https://github.com/Maniatramco/{REPO}/actions/runs/"
ME = {"login": "Maniatramco"}
BOT = {"login": "github-actions[bot]"}


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class Fake:
    def __init__(self):
        self.statuses = {}     # sha -> newest first
        self.runs = {}         # run id -> run
        self.jobs = {}         # run id -> jobs
        self.on_main = {MAIN_OLD}
        self.files = {}        # path on main -> exists
        self.vars = {}
        self.runners_online = False
        self.prs = []
        self.commits = {}
        self.sent = []
        self.events = {}       # PR number -> issue events

    def get(self, path, token, accept=None):
        if "/statuses?" in path:
            return self.statuses.get(path.split("/commits/")[1].split("/")[0], [])
        if "/compare/" in path:
            base = path.split("/compare/")[1].split("...")[0]
            return {"status": "ahead" if base in self.on_main else "diverged"}
        if "/actions/workflows/merge-gate.yml/runs" in path:
            return {"workflow_runs": sorted(self.runs.values(), key=lambda r: -r["id"])}
        if "/actions/runs/" in path and path.endswith("per_page=20") and "/jobs" in path:
            return {"jobs": self.jobs.get(int(path.split("/actions/runs/")[1].split("/")[0]), [])}
        if "/actions/runs/" in path:
            return self.runs[int(path.split("/actions/runs/")[1])]
        if "/actions/variables/" in path:
            name = path.rsplit("/", 1)[1]
            if name not in self.vars:
                raise S.urllib.error.HTTPError(path, 404, "nf", {}, None)
            return {"value": self.vars[name]}
        if "/actions/runners" in path:
            return {"runners": [{"status": "online" if self.runners_online else "offline"}]}
        if "/contents/" in path:
            p = path.split("/contents/")[1].split("?")[0]
            if p not in self.files:
                raise S.urllib.error.HTTPError(path, 404, "nf", {}, None)
            return {}
        if path.endswith("/pulls?state=open&per_page=50"):
            return self.prs
        if "/commits/" in path and path.rsplit("/", 1)[1] in self.commits:
            return self.commits[path.rsplit("/", 1)[1]]
        if "/commits/" in path and path.endswith("/pulls"):
            return [{"number": 7}]
        if "/pulls/" in path and "/files" in path:
            return []
        if "/pulls/" in path:
            return {"number": 7, "body": ""}
        if "/issues/" in path and "/comments" in path:
            return []
        if "/issues/" in path and "/events" in path:
            return self.events.get(int(path.split("/issues/")[1].split("/")[0]), [])
        raise AssertionError("unexpected GET " + path)

    def send(self, method, path, token, body=None):
        self.sent.append((method, path, body))
        if "/statuses/" in path:
            self.statuses.setdefault(path.rsplit("/", 1)[1], []).insert(0, dict(body, creator=ME, id=len(self.sent)))
            return 201, {}
        if "/actions/variables" in path:
            self.vars[body["name"]] = body["value"]
            return 204, {}
        if path.endswith("/dispatches"):
            return 204, {}
        return 200, {}


class Base(unittest.TestCase):
    def setUp(self):
        self.gh = Fake()
        S.gh_get, S.gh_send = self.gh.get, self.gh.send
        S._trust.clear()
        S._on_main_.clear()
        gate._gh_gate.clear()
        gate._placed.clear()
        gate.first_seen.clear()
        gate.dispatched.clear()
        self.gh.files[S.GATE_WF] = True

    def run_(self, rid=1, path=S.GATE_WF, event="pull_request_target", title=None, base="main", base_sha=MAIN_OLD,
             build="success", review="success", status="completed", created=None, branch=None):
        # as GitHub records them: a pull_request_target run carries the PR's own commit and branch, and the
        # PR's base (where its workflow file came from); a workflow_dispatch run carries the ref it ran from
        prt = event == "pull_request_target"
        self.gh.runs[rid] = {"id": rid, "path": path, "event": event, "status": status,
                             "head_sha": SHA if prt else base_sha, "head_branch": branch or ("fix" if prt else "main"),
                             "pull_requests": [{"number": 7, "base": {"ref": base, "sha": base_sha}}] if prt else [],
                             "conclusion": "success" if status == "completed" else None,
                             "display_title": title if title is not None else f"Merge gate PR 7 at {SHA}",
                             "created_at": created or iso(datetime.now(timezone.utc)),
                             "run_started_at": created or iso(datetime.now(timezone.utc)),
                             "updated_at": iso(datetime.now(timezone.utc))}
        self.gh.jobs[rid] = [{"name": "start", "conclusion": "success"}, {"name": "build", "conclusion": build},
                             {"name": "review", "conclusion": review}, {"name": "report", "conclusion": "success"}]

    def status(self, ctx, state, who=BOT, rid=1, sid=None):
        self.gh.statuses.setdefault(SHA, []).insert(0, {"id": sid or (len(self.gh.statuses.get(SHA, [])) + 100),
                                                        "context": ctx, "state": state, "description": "x",
                                                        "creator": who, "target_url": RUN_URL + str(rid)})


class TrustTests(Base):
    def believed(self):
        return {c: x["state"] for c, x in S.gate_statuses(REPO, SHA, "t").items()}

    def test_pass_from_the_real_gate_run_counts(self):
        self.run_()
        self.status("ci-ok", "success")
        self.status("ai-review", "success")
        self.assertEqual(self.believed(), {"ci-ok": "success", "ai-review": "success"})

    def test_pass_from_another_workflow_does_not_count(self):
        self.run_(path=".github/workflows/sneaky.yml", event="pull_request")
        self.status("ci-ok", "success")
        self.assertEqual(self.believed(), {})

    def test_pass_from_a_pr_to_another_branch_does_not_count(self):
        # a PR to a branch that carries its own merge-gate.yml runs that file, not main's
        self.run_(base="evil", base_sha=BRANCH_TIP)
        self.status("ci-ok", "success")
        self.assertEqual(self.believed(), {})

    def test_pass_from_a_base_that_is_not_mains_history_does_not_count(self):
        self.run_(base_sha=BRANCH_TIP)
        self.status("ci-ok", "success")
        self.assertEqual(self.believed(), {})

    def test_pass_from_a_pr_whose_base_was_switched_does_not_count(self):
        # opened against a branch with its own gate file, then moved to main
        self.run_()
        self.gh.events[7] = [{"event": "base_ref_changed"}]
        self.status("ci-ok", "success")
        self.assertEqual(self.believed(), {})

    def test_pass_from_a_run_started_by_hand_on_main_counts(self):
        self.run_(event="workflow_dispatch")
        self.status("ci-ok", "success")
        self.assertEqual(self.believed(), {"ci-ok": "success"})

    def test_pass_from_a_run_started_by_hand_on_a_branch_does_not_count(self):
        self.run_(event="workflow_dispatch", base_sha=BRANCH_TIP, branch="evil")
        self.status("ci-ok", "success")
        self.assertEqual(self.believed(), {})

    def test_pass_for_another_commit_does_not_count(self):
        self.run_(title="Merge gate PR 7 at ffffffffffff")
        self.status("ci-ok", "success")
        self.assertEqual(self.believed(), {})

    def test_pass_when_the_job_failed_does_not_count(self):
        # someone copies the real run's link onto a fake pass after the real review blocked
        self.run_(review="failure")
        self.status("ai-review", "failure")
        self.status("ai-review", "success")
        self.assertEqual(self.believed(), {"ai-review": "failure"})

    def test_pass_without_a_run_link_does_not_count(self):
        self.gh.statuses[SHA] = [{"id": 5, "context": "ci-ok", "state": "success", "creator": BOT, "target_url": None}]
        self.assertEqual(self.believed(), {})

    def test_bot_cannot_post_screenshots(self):
        self.run_()
        self.status("screenshots", "success")
        self.assertEqual(self.believed(), {})

    def test_failure_from_bot_counts_and_blocks(self):
        self.status("ci-ok", "failure")
        self.assertEqual(self.believed(), {"ci-ok": "failure"})

    def test_other_people_count_for_nothing(self):
        self.status("ci-ok", "success", who={"login": "ManiV91"})
        self.assertEqual(self.believed(), {})

    def test_mani_and_the_pc_count(self):
        self.status("screenshots", "success", who=ME)
        self.assertEqual(self.believed(), {"screenshots": "success"})

    def test_untrusted_pass_hides_nothing_older(self):
        self.run_()
        self.status("ci-ok", "success")                       # real
        self.status("ci-ok", "success", who={"login": "x"})   # newer, ignored
        self.assertEqual(self.believed(), {"ci-ok": "success"})

    def test_merge_needs_believed_passes(self):
        self.status("ci-ok", "success", who={"login": "x"})
        self.status("ai-review", "success", who={"login": "x"})
        self.status("screenshots", "success", who=ME)
        self.gh.get_orig = self.gh.get
        S.gh_get = lambda p, t, accept=None: {"check_runs": []} if "/check-runs" in p else self.gh.get(p, t)
        self.assertEqual(S.checks_summary(REPO, SHA, "t")[0], "running")


class GitHubSideTests(Base):
    def pr(self, minutes_ago=10):
        return {"number": 7, "draft": False, "head": {"sha": SHA}, "base": {"ref": "main"},
                "updated_at": iso(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))}

    def setUp(self):
        super().setUp()
        gate._shots = lambda repo, n, sha, token: self.gh.statuses.setdefault(sha, []).insert(
            0, {"id": 1, "context": "screenshots", "state": "success", "creator": ME})
        gate.check_commit = lambda *a, **k: self.built.append(a)
        self.built = []

    def dispatches(self):
        return [b for m, p, b in self.gh.sent if p.endswith("/dispatches")]

    def test_starts_the_gate_for_a_commit_with_no_run(self):
        self.assertFalse(gate.github_side(REPO, self.pr(), "t", set(), can_build=False))
        self.assertEqual(self.dispatches(), [{"ref": "main", "inputs": {"pr": "7", "sha": SHA}}])
        gate.github_side(REPO, self.pr(), "t", set(), can_build=False)
        self.assertEqual(len(self.dispatches()), 1)   # once

    def test_waits_for_the_pull_request_run_right_after_a_push(self):
        gate.github_side(REPO, self.pr(minutes_ago=0), "t", set(), can_build=False)
        self.assertEqual(self.dispatches(), [])

    def test_leaves_a_commit_with_a_run_alone(self):
        self.run_(status="in_progress")
        gate.github_side(REPO, self.pr(), "t", set(), can_build=False)
        self.assertEqual(self.dispatches(), [])

    def test_runs_the_screenshots_check(self):
        gate.github_side(REPO, self.pr(), "t", set(), can_build=False)
        self.assertEqual(S.gate_statuses(REPO, SHA, "t")["screenshots"]["state"], "success")

    def test_finished_commit_needs_nothing(self):
        self.status("ci-ok", "failure")
        self.status("ai-review", "error")
        gate.github_side(REPO, self.pr(), "t", set(), can_build=True)
        self.assertEqual((self.dispatches(), self.built), ([], []))

    def test_pc_backs_up_only_after_30_minutes_without_a_result(self):
        have = {}
        now = time.time()
        self.assertFalse(gate.pc_backup_needed(REPO, SHA, have, "t", now=now))
        self.assertFalse(gate.pc_backup_needed(REPO, SHA, have, "t", now=now + 29 * 60))
        self.assertTrue(gate.pc_backup_needed(REPO, SHA, have, "t", now=now + 31 * 60))

    def test_pc_waits_for_a_github_run_that_is_still_going(self):
        self.run_(status="in_progress")
        now = time.time()
        gate.pc_backup_needed(REPO, SHA, {}, "t", now=now)
        self.assertFalse(gate.pc_backup_needed(REPO, SHA, {}, "t", now=now + 31 * 60))

    def test_cloud_never_builds(self):
        gate.first_seen[SHA] = time.time() - 3600
        gate.github_side(REPO, self.pr(), "t", set(), can_build=False)
        self.assertEqual(self.built, [])

    def test_pc_builds_as_backup(self):
        gate.first_seen[SHA] = time.time() - 3600
        self.assertTrue(gate.github_side(REPO, self.pr(), "t", set(), can_build=True))
        self.assertEqual(self.built[0][0:3], (REPO, SHA, "pr"))


class PlacementTests(Base):
    def test_follows_manis_choice(self):
        self.gh.vars["BUILD_MODE"] = "pc"
        self.assertEqual(gate.place_gate(REPO, "t"), "pc")
        self.assertEqual(self.gh.vars["GATE_ON"], "pc")
        self.assertFalse(gate.github_gate(REPO, "t"))

    def test_auto_short_checks_go_to_github(self):
        self.assertEqual(gate.place_gate(REPO, "t"), "github")
        self.assertTrue(gate.github_gate(REPO, "t"))

    def test_auto_long_checks_go_to_the_pc_when_it_is_on(self):
        start = datetime.now(timezone.utc) - timedelta(minutes=14)
        for i in range(3):
            self.run_(rid=i + 1, created=iso(start))
        self.gh.runners_online = True
        self.assertEqual(gate.place_gate(REPO, "t"), "pc")
        gate._placed.clear()
        self.gh.runners_online = False
        self.assertEqual(gate.place_gate(REPO, "t"), "github")   # PC off: GitHub checks it anyway

    def test_no_workflow_on_main_no_placement(self):
        del self.gh.files[S.GATE_WF]
        self.assertIsNone(gate.place_gate(REPO, "t"))
        self.assertNotIn("GATE_ON", self.gh.vars)

    def test_writes_only_on_change_and_at_most_every_5_minutes(self):
        gate.place_gate(REPO, "t")
        n = len(self.gh.sent)
        self.assertIsNone(gate.place_gate(REPO, "t"))
        gate._placed.clear()
        gate.place_gate(REPO, "t")
        self.assertEqual(len(self.gh.sent), n)


class RecheckTests(Base):
    def test_recheck_on_github_starts_the_workflow(self):
        gate.recheck(REPO, SHA, "t", 7)
        posted = [b["context"] for m, p, b in self.gh.sent if "/statuses/" in p]
        self.assertEqual(posted, ["screenshots"])
        self.assertEqual([b["inputs"] for m, p, b in self.gh.sent if p.endswith("/dispatches")], [{"pr": "7", "sha": SHA}])

    def test_recheck_on_the_pc_marks_everything_pending(self):
        self.gh.vars["GATE_ON"] = "pc"
        gate.recheck(REPO, SHA, "t", 7)
        posted = [b["context"] for m, p, b in self.gh.sent if "/statuses/" in p]
        self.assertEqual(posted, ["ci-ok", "ai-review", "screenshots"])


if __name__ == "__main__":
    unittest.main()

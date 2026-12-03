"""Replays recorded real logs through the dashboard's stage logic and checks the exact stages shown.
Run: python -m unittest tests/test_stages.py   (from the dashboard folder)"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "app"))   # AgentDashboard keeps server.py in app/
import server as S  # noqa: E402

FX = os.path.join(HERE, "fixtures")
# The recorded logs come from private app repos, so they are NOT kept in this public repo.
# They live next to the PC dashboard (tests/fixtures); copy them here to run the replay tests.
HAVE_FX = os.path.isdir(FX)


def lines(name):
    with open(os.path.join(FX, name), encoding="utf-8", errors="replace") as f:
        return [l.rstrip("\n").lstrip("\ufeff") for l in f]


def run_obj(workflow, job_name, step_name, step_started="2026-12-03T00:00:00Z", runner="mani-pc-little-kitchen",
            steps_before=("Set up job",), steps_after=()):
    steps = [{"name": n, "status": "completed", "conclusion": "success", "started_at": step_started} for n in steps_before]
    if step_name:
        steps.append({"name": step_name, "status": "in_progress", "conclusion": None, "started_at": step_started})
    steps += [{"name": n, "status": "queued", "conclusion": None, "started_at": None} for n in steps_after]
    jobs = [{"name": "route", "status": "completed", "conclusion": "success", "runner": runner, "steps": []},
            {"name": job_name, "status": "in_progress", "conclusion": None, "runner": runner, "started_at": step_started, "steps": steps}]
    return {"workflow": workflow, "status": "in_progress", "conclusion": None, "jobs": jobs, "created_at": step_started}


def replay(log, obj):
    """Feed the log line by line (as the 2 s refresh would see it) and return the distinct (label, sub) sequence."""
    seq = []
    for i in range(1, len(log) + 1):
        if i < len(log) and '"name"' not in log[i - 1] and '"command"' not in log[i - 1]:
            continue
        st = S.claude_stage(obj, log[:i])
        key = (st["label"], st["sub"])
        if not seq or seq[-1] != key:
            seq.append(key)
    return seq


def first_ts(log):
    return next(S._line_ts(l) for l in log if S._line_ts(l))


@unittest.skipUnless(HAVE_FX, "recorded logs not present (private; kept on the PC)")
class Stages(unittest.TestCase):
    def test_plan_run_23(self):
        """#23 plan v2 (change request): only Planning, Reading code then Writing plan; no build, test or screenshot stage."""
        log = lines("lk23-plan-v2.log")
        obj = run_obj("Claude auto-fix issues", "plan", "Claude writes the task plan", first_ts(log))
        seq = replay(log, obj)
        print("\nplan #23:", seq)
        self.assertEqual({l for l, _ in seq}, {"Planning"})
        self.assertEqual(seq[0], ("Planning", "Claude started, no tool call yet"))
        self.assertIn(("Planning", "Reading code"), seq)
        self.assertEqual(seq[-1], ("Planning", "Writing plan"))

    def test_build_run_23(self):
        """#23 build after approval: Building with real sub-steps, never Planning; no screenshot stage from words."""
        log = lines("lk23-build.log")
        obj = run_obj("Claude auto-fix issues", "build", "Let Claude fix the issue", first_ts(log),
                      steps_after=("Post Before / After screenshots on the PRs Claude touched",))
        seq = replay(log, obj)
        print("\nbuild #23:", seq)
        labels = {l for l, _ in seq}
        self.assertNotIn("Planning", labels)
        self.assertNotIn("Taking screenshots", labels, "the screenshots step is still pending")
        self.assertIn(("Building", "Reading code"), seq)
        self.assertIn(("Building", "Editing files"), seq)
        self.assertEqual(seq[-1][0], "Opening PR", "the last thing Claude did in #23 was gh pr create")
        self.assertTrue(labels <= {"Building", "Testing", "Opening PR"}, labels)
        firsts = {}
        for k, v in enumerate(seq):
            firsts.setdefault(v, k)
        self.assertLess(firsts[("Building", "Reading code")], firsts[("Building", "Editing files")])

    def test_pending_step_never_shown(self):
        obj = run_obj("Claude auto-fix issues", "build", None, steps_before=("Set up job", "Let Claude fix the issue"),
                      steps_after=("Post Before / After screenshots on the PRs Claude touched",))
        st = S.claude_stage(obj, [])
        self.assertEqual((st["label"], st["sub"]), ("Building", "Between steps"))
        self.assertNotEqual(st["label"], "Taking screenshots")

    def test_screenshot_step(self):
        obj = run_obj("Claude auto-fix issues", "build", "Post Before / After screenshots on the PRs Claude touched")
        st = S.claude_stage(obj, [])
        self.assertEqual(st["label"], "Taking screenshots")
        self.assertTrue(st["ev_src"].startswith("GitHub step:"))

    def test_pr_screenshots_run(self):
        with open(os.path.join(FX, "lk-prshots.jobs.json"), encoding="utf-8") as f:
            jobs = json.load(f)["jobs"]
        steps = [s["name"] for s in jobs[0]["steps"]]
        seen = []
        for i, name in enumerate(steps):
            js = [{**jobs[0], "status": "in_progress", "runner_name": None, "runner": "mani-pc-little-kitchen",
                   "steps": [{**s, "status": "completed" if k < i else "in_progress" if k == i else "queued"} for k, s in enumerate(jobs[0]["steps"])]}]
            st = S.claude_stage({"workflow": "PR screenshots", "status": "in_progress", "conclusion": None, "jobs": js, "created_at": None}, [])
            seen.append(st["label"])
        print("\npr-screenshots:", list(zip(steps, seen)))
        self.assertEqual(set(seen), {"Taking screenshots"})

    def test_text_never_makes_a_stage(self):
        """Words in Claude's text ("taking screenshots", "running tests") are not evidence."""
        log = ['2026-12-03T09:00:01.0000000Z   "type": "assistant",',
               '2026-12-03T09:00:01.0000000Z         "text": "Now taking screenshots and running tests with playwright",']
        st = S.claude_stage(run_obj("Claude auto-fix issues", "build", "Let Claude fix the issue", "2026-12-03T09:00:00Z"), log)
        self.assertEqual((st["label"], st["sub"]), ("Building", "Claude started, no tool call yet"))

    def test_evidence_has_time_and_source(self):
        log = lines("lk23-plan-v2.log")
        st = S.claude_stage(run_obj("Claude auto-fix issues", "plan", "Claude writes the task plan", first_ts(log)), log)
        self.assertRegex(st["ev_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(st["ev_src"].startswith("Claude tool call:"))

    def test_waiting_for_approval_step(self):
        st = S.claude_stage(run_obj("Claude auto-fix issues", "plan", "Wait for the owner's approval"), [])
        self.assertEqual((st["tstage"], st["label"]), (1, "Waiting for you"))

    def test_review_workflow(self):
        log = ['2026-12-03T09:00:02.0000000Z         "name": "Read",']
        st = S.claude_stage(run_obj("Claude on @claude mentions", "claude", "Run Claude", "2026-12-03T09:00:00Z"), log)
        self.assertEqual((st["label"], st["sub"]), ("Reviewing", "Reading code"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

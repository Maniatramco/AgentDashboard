"""Unit tests for Deploy (live content without a Play release) in app/server.py.
No network: GitHub calls are replaced with a fake.
Run: python3 tests/deploy_test.py
"""
import base64
import json
import os
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import server as S  # noqa: E402

MAIN = "m" * 40
LIVE = "l" * 40
PLAY = "p" * 40


def run(sha, status="completed", conclusion="success", rid=1):
    return {"id": rid, "status": status, "conclusion": conclusion, "head_sha": sha, "html_url": f"https://x/{rid}",
            "created_at": "2026-12-07T05:00:00Z", "updated_at": "2026-12-07T05:05:00Z",
            "head_commit": {"message": "feat: thing\n\nbody"}, "triggering_actor": {"login": "Maniatramco"}}


class FakeGitHub:
    def __init__(self):
        self.cfg = {"live": "the web app on the Oracle server", "native": [r"^android/", r"^capacitor\.config\.json$"]}
        self.has_wf = True
        self.runs = [run(LIVE)]
        self.compare = {}   # "a...b" -> {"ahead_by", "commits", "files"}
        self.sent = []
        self.vars = {}      # repo variables (BUILD_ON, BUILD_MODE)
        self.runners = []   # the repo's PC runners
        self.builds = []    # finished play-release runs: (seconds, runner name)
        self.queued = []    # queued runs: (minutes waiting, labels)

    def get(self, path, token, accept=None):
        if path.endswith(f"contents/{S.DEPLOY_CFG}?ref=main"):
            if self.cfg is None:
                raise urllib.error.HTTPError(path, 404, "nf", {}, None)
            return {"content": base64.b64encode(json.dumps(self.cfg).encode()).decode()}
        if "/contents/.github/workflows/" in path:
            if not self.has_wf:
                raise urllib.error.HTTPError(path, 404, "nf", {}, None)
            return {}
        if f"/actions/workflows/{S.DEPLOY_WF}/runs" in path:
            return {"workflow_runs": self.runs}
        if "/compare/" in path:
            return self.compare[path.split("/compare/")[1]]
        if path.endswith("/commits/main"):
            return {"sha": MAIN}
        if "/actions/variables/" in path:
            name = path.rsplit("/", 1)[1]
            if name not in self.vars:
                raise urllib.error.HTTPError(path, 404, "nf", {}, None)
            return {"name": name, "value": self.vars[name]}
        if path.endswith("/actions/runners"):
            return {"runners": self.runners}
        if "/actions/workflows/play-release.yml/runs" in path:
            return {"workflow_runs": [{**run(LIVE, rid=100 + i), "name": "Play Store release"} for i in range(len(self.builds))]}
        if "/actions/runs?status=queued" in path:
            now = S.datetime.now(S.timezone.utc)
            return {"workflow_runs": [{**run(LIVE, status="queued", conclusion=None, rid=200 + i),
                                       "created_at": (now - S.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")}
                                      for i, (m, _) in enumerate(self.queued)] if "little-kitchen" in path else []}
        if "/actions/runs/" in path and path.endswith("/jobs?per_page=20"):
            rid = int(path.split("/actions/runs/")[1].split("/")[0])
            if rid >= 200:
                return {"jobs": [{"name": "build", "status": "queued", "conclusion": None, "runner_name": None,
                                  "labels": self.queued[rid - 200][1], "steps": []}]}
            secs, runner = self.builds[rid - 100]
            return {"jobs": [{"name": "build", "status": "completed", "conclusion": "success", "runner_name": runner,
                              "started_at": "2026-12-07T05:00:00Z",
                              "completed_at": (S.parse_time("2026-12-07T05:00:00Z") + S.timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              "steps": []}]}
        raise AssertionError("unexpected GET " + path)

    def send(self, method, path, token, body=None):
        self.sent.append((method, path, body))
        if "/actions/variables" in path:
            if method == "PATCH" and body["name"] not in self.vars:
                return 404, {"message": "Not Found"}
            self.vars[body["name"]] = body["value"]
            return (204 if method == "PATCH" else 201), {}
        return 204, {}


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self._old = S.gh_get, S.gh_send
        S.gh_get, S.gh_send = self.gh.get, self.gh.send
        S.job_cache.clear()          # job lists are cached by run id across calls

    def tearDown(self):
        S.gh_get, S.gh_send = self._old

    def test_not_set_up_without_config(self):
        self.gh.cfg = None
        self.assertEqual(S.deploy_summary("little-kitchen", "t", MAIN, PLAY), {"set_up": False})

    def test_config_without_workflow_says_so(self):
        self.gh.has_wf = False
        d = S.deploy_summary("little-kitchen", "t", MAIN, PLAY)
        self.assertFalse(d["set_up"])
        self.assertIn("not on main", d["block"])

    def test_main_ahead_of_live_can_deploy(self):
        self.gh.compare[f"{LIVE}...{MAIN}"] = {"ahead_by": 2, "commits": [
            {"sha": "a", "commit": {"message": "fix: one"}}, {"sha": "b", "commit": {"message": "feat: two\n\nx"}}]}
        self.gh.compare[f"{PLAY}...{MAIN}"] = {"files": [{"filename": "src/App.jsx"}]}
        d = S.deploy_summary("little-kitchen", "t", MAIN, PLAY)
        self.assertTrue(d["set_up"])
        self.assertEqual(d["ahead"], 2)
        self.assertEqual([c["title"] for c in d["commits"]], ["feat: two", "fix: one"])
        self.assertEqual(d["needs_play"], [])
        self.assertIsNone(d["block"])
        self.assertEqual(d["current"]["commit"], LIVE)

    def test_native_change_is_flagged(self):
        self.gh.compare[f"{LIVE}...{MAIN}"] = {"ahead_by": 1, "commits": []}
        self.gh.compare[f"{PLAY}...{MAIN}"] = {"files": [{"filename": "src/App.jsx"}, {"filename": "android/app/build.gradle"},
                                                          {"filename": "capacitor.config.json"}]}
        d = S.deploy_summary("little-kitchen", "t", MAIN, PLAY)
        self.assertEqual(d["needs_play"], ["android/app/build.gradle", "capacitor.config.json"])

    def test_already_live_blocks(self):
        self.gh.runs = [run(MAIN)]
        d = S.deploy_summary("little-kitchen", "t", MAIN, MAIN)
        self.assertEqual(d["ahead"], 0)
        self.assertIn("already live", d["block"])

    def test_running_deploy_blocks(self):
        self.gh.runs = [run(MAIN, status="in_progress", conclusion=None, rid=2), run(LIVE)]
        self.gh.compare[f"{LIVE}...{MAIN}"] = {"ahead_by": 1, "commits": []}
        d = S.deploy_summary("little-kitchen", "t", MAIN, None)
        self.assertIn("running", d["block"])

    def test_never_deployed_can_deploy(self):
        self.gh.runs = [run(LIVE, conclusion="failure")]
        d = S.deploy_summary("little-kitchen", "t", MAIN, None)
        self.assertIsNone(d["current"])
        self.assertIsNone(d["block"])

    def test_bad_pattern_is_ignored(self):
        self.assertEqual(S.native_changes(["(", r"^android/"], [{"filename": "android/x"}, {"filename": "src/y"}]), ["android/x"])

    def test_dispatch_starts_the_workflow_on_main(self):
        self.gh.compare[f"{LIVE}...{MAIN}"] = {"ahead_by": 1, "commits": []}
        code, res = S.act({"action": "deploy", "repo": "little-kitchen"})
        self.assertEqual(code, 200)
        self.assertEqual(self.gh.sent, [("POST", f"repos/{S.full('little-kitchen')}/actions/workflows/{S.DEPLOY_WF}/dispatches", {"ref": "main"})])

    def test_dispatch_refused_when_live(self):
        self.gh.runs = [run(MAIN)]
        code, res = S.act({"action": "deploy", "repo": "little-kitchen"})
        self.assertEqual(code, 409)
        self.assertEqual(self.gh.sent, [])

    def test_builds_on_github_unless_the_variable_says_pc(self):
        self.assertEqual(S.build_on("little-kitchen", "t"), "github")
        self.gh.vars["BUILD_ON"] = "PC"
        self.assertEqual(S.build_on("little-kitchen", "t"), "pc")
        self.assertEqual(S.build_mode("little-kitchen", "t"), "pc")       # set before BUILD_MODE existed
        self.gh.vars["BUILD_ON"] = "something else"
        self.assertEqual(S.build_on("little-kitchen", "t"), "github")
        self.assertEqual(S.build_mode("little-kitchen", "t"), "auto")     # default: the coordinator decides

    def test_switch_sets_the_mode_and_where(self):
        code, res = S.act({"action": "build_on", "repo": "little-kitchen", "where": "pc"})
        self.assertEqual((code, self.gh.vars), (200, {"BUILD_MODE": "pc", "BUILD_ON": "pc"}))
        code, res = S.act({"action": "build_on", "repo": "little-kitchen", "where": "auto"})
        self.assertEqual((code, self.gh.vars["BUILD_MODE"], self.gh.vars["BUILD_ON"]), (200, "auto", "pc"))
        self.assertEqual(S.act({"action": "build_on", "repo": "little-kitchen", "where": "moon"})[0], 400)
        self.assertEqual(S.act({"action": "build_on", "repo": "not-an-app", "where": "pc"})[0], 400)

    def place(self, busy=0):
        return S.choose_place("little-kitchen", "t", "publish", busy=busy)

    def test_short_builds_run_on_github(self):
        self.gh.builds = [(180, "GitHub Actions 1"), (200, "GitHub Actions 2"), (400, "mani-pc-little-kitchen")]
        self.gh.runners = [{"status": "online"}]
        p = self.place()
        self.assertEqual((p["where"], p["alert"]), ("github", None))
        self.assertEqual((p["github_s"], p["pc_s"]), (200, 400))

    def test_long_builds_go_to_the_pc_when_it_is_on(self):
        self.gh.builds = [(870, "GitHub Actions 1"), (420, "mani-pc-book")]
        self.gh.runners = [{"status": "online"}]
        p = self.place()
        self.assertEqual(p["where"], "pc")
        self.assertIn("14 min on GitHub", p["reason"])
        self.assertIn("7 min there", p["reason"])

    def test_long_build_with_the_pc_off_stays_on_github_and_asks(self):
        self.gh.builds = [(870, "GitHub Actions 1")]
        self.gh.runners = [{"status": "offline"}]
        p = self.place()
        self.assertEqual(p["where"], "github")
        self.assertIn("Start runners", p["alert"])

    def test_busy_github_sends_even_short_builds_to_the_pc(self):
        self.gh.builds = [(180, "GitHub Actions 1")]
        self.gh.runners = [{"status": "online"}]
        self.gh.queued = [(5, ["ubuntu-latest"])]
        busy = S.github_busy("t")
        self.assertGreaterEqual(busy, 300)
        self.assertEqual(self.place(busy)["where"], "pc")
        self.gh.queued = [(5, ["self-hosted", "mani-pc"])]      # waiting for the PC is not GitHub being busy
        self.assertEqual(S.github_busy("t"), 0)

    def test_chosen_place_wins_over_auto(self):
        self.gh.builds = [(870, "GitHub Actions 1")]
        self.gh.runners = [{"status": "online"}]
        self.gh.vars["BUILD_MODE"] = "github"
        self.assertEqual(self.place()["where"], "github")
        self.gh.vars["BUILD_MODE"] = "pc"
        self.gh.runners = [{"status": "offline"}]
        p = self.place()
        self.assertEqual(p["where"], "pc")
        self.assertIn("Start runners", p["alert"])

    def test_promote_runs_on_github_in_auto(self):
        self.gh.builds = [(870, "GitHub Actions 1")]
        self.gh.runners = [{"status": "online"}]
        self.assertEqual(S.choose_place("little-kitchen", "t", "promote", busy=0)["where"], "github")

    def test_place_build_sets_build_on_only_when_it_changes(self):
        self.gh.builds = [(870, "GitHub Actions 1")]
        self.gh.runners = [{"status": "online"}]
        S.place_build("little-kitchen", "t", "publish")
        self.assertEqual(self.gh.vars.get("BUILD_ON"), "pc")
        self.gh.sent.clear()
        S.place_build("little-kitchen", "t", "publish")
        self.assertEqual(self.gh.sent, [])

    def test_test_builds_are_not_releases(self):
        self.assertTrue(S.is_test_build({"display_title": "Test build (nothing uploaded)"}))
        self.assertFalse(S.is_test_build({"display_title": "Play Store release"}))
        self.assertFalse(S.is_test_build({}))

    def test_a_test_build_is_still_a_release_run(self):
        # GitHub puts the run's own title in "name" once the workflow sets run-name; the file tells what it is
        self.assertTrue(S.is_release_wf("Test build (nothing uploaded)", ".github/workflows/play-release.yml"))
        self.assertTrue(S.is_release_wf("Anything", ".github/workflows/" + S.DEPLOY_WF))
        self.assertTrue(S.is_release_wf("Play Store release"))
        self.assertFalse(S.is_release_wf("Test build (nothing uploaded)", ".github/workflows/pr-screenshots.yml"))
        self.assertFalse(S.is_release_wf("PR screenshots", None))

    def test_githubs_machines_are_not_pc_workers(self):
        self.assertTrue(S.on_github("GitHub Actions 1000000853"))
        self.assertFalse(S.on_github("mani-pc-little-kitchen-2"))
        self.assertFalse(S.on_github(None))

    def test_dispatch_refused_for_unknown_app(self):
        code, _ = S.act({"action": "deploy", "repo": "not-an-app"})
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)

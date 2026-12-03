"""Server-side tests for the Org > Repo > Branch switcher: blocked owners are never called, unblocking needs the
typed name, the setting survives a restart, watched repos join REPOS. No network: GitHub calls are recorded and faked.
Run: python -m unittest tests.test_context   (from the dashboard folder)"""
import importlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "app"))


class FakeHTTP:
    """Records every URL the server tries to open; answers like GitHub would for the 'user' and 'user/orgs' calls."""
    def __init__(self):
        self.urls = []

    def __call__(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.urls.append(url)
        body = {"login": "Maniatramco"} if url.endswith("/user") else [] if "user/orgs" in url else {}

        class R:
            status = 200
            headers = {}

            def read(self_inner):
                return json.dumps(body).encode()

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False
        return R()


class Context(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        import server
        self.S = importlib.reload(server)
        self.S.HERE = self.tmp
        self.S.SETTINGS_FILE = os.path.join(self.tmp, "settings.json")
        self.fake = FakeHTTP()
        self._orig = urllib.request.urlopen
        urllib.request.urlopen = self.fake
        self.S.token_cached = lambda: "test-token"

    def tearDown(self):
        urllib.request.urlopen = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_blocked_list(self):
        self.assertEqual(self.S.settings()["blocked_owners"], ["ManiV91", "nexnura-ai"])

    def test_blocked_owner_is_never_called(self):
        for path in ("repos/ManiV91/x", "repos/nexnura-ai/y/branches", "orgs/nexnura-ai/repos", "users/maniv91", "repos/MANIV91/z/pulls"):
            with self.assertRaises(self.S.BlockedOwner):
                self.S.gh_get(path, "t")
            code, _ = self.S.gh_send("POST", path, "t", {"a": 1})
            self.assertEqual(code, 403)
        self.assertFalse([u for u in self.fake.urls if "maniv91" in u.lower() or "nexnura" in u.lower()], self.fake.urls)

    def test_context_api_lists_blocked_but_never_calls_them(self):
        out = self.S.context_api("owners", {})
        names = {o["login"]: o["blocked"] for o in out["owners"]}
        self.assertEqual(names, {"Maniatramco": False, "ManiV91": True, "nexnura-ai": True})
        for kind in ("repos", "branches", "ready"):
            with self.assertRaises(self.S.BlockedOwner):
                self.S.context_api(kind, {"owner": "nexnura-ai", "repo": "anything"})
        self.assertFalse([u for u in self.fake.urls if "maniv91" in u.lower() or "nexnura" in u.lower()], self.fake.urls)

    def test_setting_survives_restart(self):
        path = self.S.SETTINGS_FILE
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"blocked_owners": ["ManiV91", "nexnura-ai", "someorg"], "watched": ["acme/app"],
                       "context": {"owner": "Maniatramco", "repo": "Book", "branch": "main"}}, f)
        import server
        S2 = importlib.reload(server)          # a fresh process reads the same file
        S2.HERE, S2.SETTINGS_FILE = self.tmp, path
        st = S2.settings()
        self.assertEqual(st["blocked_owners"], ["ManiV91", "nexnura-ai", "someorg"])
        self.assertEqual(st["context"], {"owner": "Maniatramco", "repo": "Book", "branch": "main"})
        S2.apply_watched()
        self.assertEqual(S2.REPOS, ["little-kitchen", "muddy-paws-spa", "Book", "Lapi", "acme/app"])
        self.assertEqual(S2.full("acme/app"), "acme/app")
        self.assertEqual(S2.full("Book"), "Maniatramco/Book")

    def test_watched_repo_of_blocked_owner_is_dropped(self):
        with open(self.S.SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({"watched": ["ManiV91/secret", "acme/app"]}, f)
        self.S.apply_watched()
        self.assertNotIn("ManiV91/secret", self.S.REPOS)
        self.assertIn("acme/app", self.S.REPOS)
        self.S.REPOS[:] = self.S.CORE_REPOS


class UnblockNeedsTypedName(unittest.TestCase):
    """POST /api/settings through the real handler: removing a blocked owner without confirm_unblock is refused."""
    def setUp(self):
        import server
        self.S = importlib.reload(server)
        self.tmp = tempfile.mkdtemp()
        self.S.HERE = self.tmp
        self.S.SETTINGS_FILE = os.path.join(self.tmp, "settings.json")
        self.S.token_cached = lambda: "t"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def post(self, body):
        import io
        h = self.S.Handler.__new__(self.S.Handler)
        raw = json.dumps(body).encode()
        h.path = "/api/settings"
        h.headers = {"X-Dashboard": "1", "Content-Length": str(len(raw)), "Content-Type": "application/json", "Host": "127.0.0.1:8765"}
        h.rfile = io.BytesIO(raw)
        sent = {}
        h._ok_origin = lambda: True
        h._send = lambda code, obj: sent.update(code=code, obj=obj)
        h.do_POST()
        return sent

    def test_unblock_without_typed_name_is_refused(self):
        r = self.post({"blocked_owners": ["nexnura-ai"]})
        self.assertEqual(r["code"], 400)
        self.assertIn("Type ManiV91", r["obj"]["message"])
        self.assertEqual(self.S.settings()["blocked_owners"], ["ManiV91", "nexnura-ai"])

    def test_unblock_with_typed_name(self):
        r = self.post({"blocked_owners": ["nexnura-ai"], "confirm_unblock": "ManiV91"})
        self.assertEqual(r["code"], 200)
        self.assertEqual(self.S.settings()["blocked_owners"], ["nexnura-ai"])

    def test_blocking_more_needs_no_confirm(self):
        r = self.post({"blocked_owners": ["ManiV91", "nexnura-ai", "other-org"]})
        self.assertEqual(r["code"], 200)
        self.assertIn("other-org", self.S.settings()["blocked_owners"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

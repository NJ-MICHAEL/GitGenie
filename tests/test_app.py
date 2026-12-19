import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.parse

import app


class Desk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "token").write_text("fake_token")
        (root / "password").write_text("test-password")
        config = patch.multiple(app, DB=str(root / "desk.db"), USER="example",
                                AUTH="on", TOKEN_FILE=root / "token",
                                PASSWORD_FILE=root / "password")
        config.start()
        self.addCleanup(config.stop)
        env = patch.dict(app.os.environ, {"EXTRA_RELEASE_REPOS": ""})
        env.start()
        self.addCleanup(env.stop)
        app.initialize()

    def test_config(self):
        app.validate_config()
        with patch.object(app, "USER", ""):
            with self.assertRaises(ValueError):
                app.validate_config()
        self.assertEqual(app.watched_repositories([]), [])

    def test_releases(self):
        now = "2026-01-01T00:00:00+00:00"
        old = dict(id=1, published=now)
        new = dict(id=2, published="2026-01-02T00:00:00+00:00")
        self.assertEqual(app.record_releases("a/b", [old], now), 0)
        self.assertEqual(app.record_releases("a/b", [new, old], now), 1)
        self.assertEqual(app.record_releases("a/b", [new], now), 0)
        app.mark_release_read(2)
        self.assertEqual(app.release_dashboard()[0], 0)

    def test_sync(self):
        issue = dict(id=1, number=2, title="<sample>", state="open",
                     repository_url="https://api.github.com/repos/a/b", labels=[],
                     html_url="https://github.com/a/b/issues/2", comments=1,
                     created_at=app.now(), updated_at=app.now())
        comments = []
        def fetch(request, timeout):
            if "/search/issues" in request.full_url:
                result = dict(items=[issue], total_count=1, incomplete_results=False)
            elif "/comments?" in request.full_url:
                result = comments
            else:
                result = []
            response = io.BytesIO(json.dumps(result).encode())
            response.headers = {}
            return response
        with patch.object(app.urllib.request, "urlopen", fetch):
            for i, name in enumerate(["other", "example", "robot[bot]", "other"]):
                comments.append(dict(id=i+1, user=dict(login=name), body="hello",
                                     created_at=app.now(), updated_at=app.now()))
                if i == 0:
                    app.synchronize()
            issue["state"] = "closed"
            app.synchronize()
        cached = app.load()["issues"][0]
        self.assertEqual([c["id"] for c in app.unread_comments(cached, app.get_read_ids())], [4])
        self.assertTrue(app.mark_comments_read(1, [4]))
        self.assertEqual(app.get_issue_events()[0], 1)
        self.assertIn(b"&lt;sample&gt;", app.render({"state": ["closed"]}))

    def test_maintainer_upgrade_and_sync(self):
        def item(id, repo, author, title, state="open"):
            return dict(id=id, number=id, title=title, state=state,
                        repository_url="https://api.github.com/repos/" + repo,
                        html_url=f"https://github.com/{repo}/issues/{id}",
                        user=dict(login=author), labels=[], comments=1,
                        created_at=app.now(), updated_at=app.now())
        outgoing = item(1, "a/b", "example", "Existing submitted issue")
        incoming = item(2, "example/project", "visitor", "Incoming report <test>")
        own = item(3, "example/project", "example", "Own report")
        private = item(4, "example/private", "visitor", "Private report")
        pr = item(5, "example/project", "contributor", "Community change")
        merged = item(6, "example/project", "contributor", "Merged contribution", "closed")
        merged["pull_request"] = {"merged_at": app.now()}
        # Simulate an existing 0.2 database with an unread submitted reply.
        app.save({"issues": [app.issue_record(outgoing)], "comment_tracking_initialized": True})
        comments = {1: [11], 2: [21], 3: []}
        found_releases = []
        fail_search = False
        def fetch(request, timeout):
            parsed = urllib.parse.urlparse(request.full_url)
            q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
            if parsed.path == "/users/example/repos":
                result = [dict(full_name="example/project", private=False),
                          dict(full_name="example/empty", private=False),
                          dict(full_name="example/private", private=True),
                          dict(full_name="someone/other", private=False)]
            elif parsed.path == "/search/issues":
                items = ([pr, merged] if "is:pr" in q else
                         [incoming, own, private] if "user:example" in q else [outgoing, own])
                result = dict(items=items, total_count=len(items), incomplete_results=fail_search)
            elif parsed.path.endswith("/comments"):
                number = int(parsed.path.split("/")[-2])
                result = [dict(id=cid, user=dict(login="visitor"), body="reply",
                               created_at=app.now(), updated_at=app.now()) for cid in comments[number]]
            elif parsed.path.endswith("/releases"):
                found_releases.append(parsed.path)
                result = []
            else:
                raise AssertionError(parsed.path)
            response = io.BytesIO(json.dumps(result).encode())
            response.headers = {}
            return response
        with patch.object(app.urllib.request, "urlopen", fetch):
            app.synchronize()
            cache = app.load()
            self.assertEqual([r["name"] for r in cache["maintainer"]["repositories"]],
                             ["example/empty", "example/project"])
            self.assertEqual({i["id"] for i in cache["issues"]}, {1, 2, 3})
            self.assertEqual({i["id"] for i in cache["issues"] if i["incoming"]}, {2})
            self.assertIn("/repos/example/empty/releases", found_releases)
            self.assertNotIn("/repos/example/private/releases", found_releases)
            self.assertIn((2, 21), app.get_read_ids())
            self.assertNotIn((1, 11), app.get_read_ids())
            self.assertIn(b"example/empty", app.render({"view": ["repos"]}))
            self.assertIn(b"Incoming report &lt;test&gt;", app.render({"view": ["incoming"]}))
            self.assertNotIn(b"Existing submitted issue", app.render({"view": ["incoming"]}))
            self.assertNotIn(b"Incoming report", app.render({"view": ["submitted"]}))
            self.assertIn(b"Community change", app.render({"view": ["pulls"]}))
            self.assertIn(b"Merged", app.render({"view": ["pulls"]}))
            comments[2].append(22)
            app.synchronize()
            cached_incoming = next(i for i in app.load()["issues"] if i["id"] == 2)
            self.assertEqual([c["id"] for c in app.unread_comments(cached_incoming, app.get_read_ids())], [22])
            self.assertTrue(app.mark_comments_read(2, [22]))
            before = app.load()
            fail_search = True
            with self.assertRaises(RuntimeError):
                app.synchronize()
            self.assertEqual(app.load(), before)

    def test_http(self):
        def request(method, path, auth=False, form=None):
            body = urllib.parse.urlencode(form or {})
            headers = [f"{method} {path} HTTP/1.0", f"Content-Length: {len(body)}",
                       "Content-Type: application/x-www-form-urlencoded"]
            if auth:
                headers.append("Authorization: Basic " + base64.b64encode(b"admin:test-password").decode())
            class Client:
                output = io.BytesIO()

                def makefile(self, *args):
                    return io.BytesIO("\r\n".join(headers + ["", body]).encode())

                def sendall(self, data):
                    self.output.write(data)
            client = Client()
            app.Handler(client, ("127.0.0.1", 1), None)
            return int(client.output.getvalue().split()[1])

        self.assertEqual(request("GET", "/health"), 200)
        self.assertEqual(request("GET", "/favicon.ico"), 302)
        self.assertEqual(request("GET", "/"), 401)
        self.assertEqual(request("POST", "/sync"), 401)
        self.assertEqual(request("GET", "/", True), 200)
        self.assertEqual(request("POST", "/sync", True, {"csrf": "bad"}), 403)
        self.assertEqual(request("POST", "/event-read", True,
                                 {"csrf": app.CSRF_TOKEN, "event": 1}), 303)

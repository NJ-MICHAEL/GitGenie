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
        self.assertEqual(request("GET", "/"), 401)
        self.assertEqual(request("POST", "/sync"), 401)
        self.assertEqual(request("GET", "/", True), 200)
        self.assertEqual(request("POST", "/sync", True, {"csrf": "bad"}), 403)
        self.assertEqual(request("POST", "/event-read", True,
                                 {"csrf": app.CSRF_TOKEN, "event": 1}), 303)

import base64
import io
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from urllib.parse import urlencode
import app
import onboarding


class Setup(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(tmp)
        self.enterContext(patch.dict(app.os.environ, {}))
        self.enterContext(patch.object(onboarding, "CONFIG", root / "config/settings.json"))
        self.enterContext(patch.multiple(app, USER="", SETTINGS=None, PENDING=False,
                                        DB=str(root / "data/desk.db"), INTERVAL=14400))
        self.enterContext(patch("builtins.print"))
        self.thread = self.enterContext(patch.object(app.threading, "Thread"))
        self.check = self.enterContext(patch.object(onboarding, "check_github"))
        self.fields = dict(code=onboarding.CODE, user="example", token="test_api_token",
                           repos="one/two, three/four", interval="3600", password="example-test-pass",
                           confirm="example-test-pass", csrf=app.CSRF_TOKEN)
        app.bootstrap()

    def request(self, path="/", form=None, password=None):
        method = "GET" if form is None else "POST"
        body = urlencode(form or {})
        headers = [f"{method} {path} HTTP/1.0", f"Content-Length: {len(body)}",
                   "Content-Type: application/x-www-form-urlencoded"]
        if password:
            headers.append("Authorization: Basic " + base64.b64encode(("admin:" + password).encode()).decode())

        class Socket:
            output = io.BytesIO()

            def makefile(self, *args):
                return io.BytesIO("\r\n".join(headers + ["", body]).encode())

            def sendall(self, packet):
                self.output.write(packet)

        sock = Socket()
        app.Handler(sock, ("127.0.0.1", 1), None)
        return sock.output.getvalue()

    def test_first_run(self):
        page = self.request()
        self.assertIn(b"Connect GitHub", page)
        self.assertNotIn(onboarding.CODE.encode(), page)
        self.assertIn(b"403 Forbidden", self.request("/sync", self.fields))
        self.assertIn(b"403 Forbidden", self.request("/setup", dict(self.fields, csrf="bad")))
        self.assertIn(b"Check the setup code", self.request("/setup", dict(self.fields, code="bad")))
        self.assertIn(b"must match", self.request("/setup", dict(self.fields, confirm="bad")))
        self.check.assert_not_called()
        self.assertFalse(onboarding.CONFIG.exists())

    def test_api_error(self):
        self.check.side_effect = onboarding.SetupError("GitHub declined")
        page = self.request("/setup", self.fields)
        self.assertIn(b"GitHub declined", page)
        self.assertNotIn(self.fields["token"].encode(), page)
        self.assertFalse(onboarding.CONFIG.exists())
        self.thread.assert_not_called()

    def test_setup_and_restart(self):
        self.assertIn(b"303 See Other", self.request("/setup", self.fields))
        self.thread.assert_called_once()
        self.assertNotIn(self.fields["password"], onboarding.CONFIG.read_text())
        self.assertEqual(onboarding.CONFIG.stat().st_mode & 0o777, 0o600)
        self.assertIn(b"409 Conflict", self.request("/setup", self.fields))
        self.assertIn(b"401 Unauthorized", self.request())
        self.assertIn(b"401 Unauthorized", self.request(password="incorrect"))
        app.SETTINGS, app.USER = None, ""
        app.bootstrap()
        self.assertEqual(app.github_token(), self.fields["token"])
        self.assertEqual(app.INTERVAL, 3600)
        self.assertEqual(app.watched_repositories([]), ["one/two", "three/four"])
        self.assertIn(b"Open issues", self.request(password=self.fields["password"]))
        self.assertNotIn(b"Connect GitHub", self.request("/setup"))

    def test_existing_database(self):
        app.save({"account": "old"})
        with self.assertRaises(RuntimeError):
            app.bootstrap()

    def test_legacy(self):
        app.PENDING = False
        app.USER = "legacy"
        with patch.object(app, "validate_config") as validate:
            app.bootstrap()
            validate.assert_called_once()
        self.assertFalse(app.PENDING)
        self.assertEqual(app.load()["account"], "legacy")

import base64
import re
import secrets
import threading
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
                                        DB=str(root / "data/desk.db"), INTERVAL=14400,
                                        CSRF_TOKEN=secrets.token_urlsafe(32), SESSIONS={}, LOGIN_FAILURES=[],
                                        SYNC_WAKE=threading.Event(), ALLOW_LAN_HTTP=False))
        self.enterContext(patch("builtins.print"))
        self.thread = self.enterContext(patch.object(app.threading, "Thread"))
        self.check = self.enterContext(patch.object(onboarding, "check_github"))
        self.fields = dict(code=onboarding.CODE, user="example", token="test_api_token",
                           repos="one/two, three/four", interval="3600", password="example-test-pass",
                           confirm="example-test-pass", csrf=app.CSRF_TOKEN)
        app.bootstrap()

    def request(self, path="/", form=None, password=None, cookie="", host="", forwarded="", peer="127.0.0.1"):
        method = "GET" if form is None else "POST"
        body = urlencode(form or {})
        headers = [f"{method} {path} HTTP/1.0", f"Content-Length: {len(body)}",
                   "Content-Type: application/x-www-form-urlencoded"]
        if host:
            headers.append("Host: " + host)
        if forwarded:
            headers.append("X-Forwarded-Proto: " + forwarded)
        if cookie:
            headers.append("Cookie: " + cookie)
        if password:
            headers.append("Authorization: Basic " + base64.b64encode(("admin:" + password).encode()).decode())

        class Socket:
            output = io.BytesIO()

            def makefile(self, *args):
                return io.BytesIO("\r\n".join(headers + ["", body]).encode())

            def sendall(self, packet):
                self.output.write(packet)

        sock = Socket()
        app.Handler(sock, (peer, 1), None)
        return sock.output.getvalue()

    def login(self, password=None):
        page = self.request("/login")
        nonce = re.search(rb"Set-Cookie: __Host-gitgenie-login=([A-Za-z0-9_-]+);", page)[1].decode()
        return self.request("/login", {"nonce": nonce, "username": "admin", "password": password or self.fields["password"]},
                            cookie=app.LOGIN_COOKIE + "=" + nonce)

    def session(self, password=None):
        response = self.login(password)
        self.assertIn(b"303 See Other", response)
        self.assertIn(b"Secure; HttpOnly; SameSite=Strict", response)
        token = re.search(rb"Set-Cookie: __Host-gitgenie=([A-Za-z0-9_-]+);", response)[1].decode()
        return app.SESSION_COOKIE + "=" + token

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
        self.assertIn(b"Location: /login", self.request())
        self.assertIn(b"Location: /login", self.request(password=self.fields["password"]))
        self.assertIn(b"Incorrect username or password", self.login("incorrect"))
        app.SETTINGS, app.USER = None, ""
        app.bootstrap()
        self.assertEqual(app.github_token(), self.fields["token"])
        self.assertEqual(app.INTERVAL, 3600)
        self.assertEqual(app.watched_repositories([]), ["one/two", "three/four"])
        self.assertIn(b"Open issues", self.request(cookie=self.session()))
        self.assertNotIn(b"Connect GitHub", self.request("/setup"))

    def test_session_throttling_logout_and_expiry(self):
        self.request("/setup", self.fields)
        self.assertIn(b"403 Forbidden", self.request("/login", {"nonce": "fake", "username": "admin", "password": self.fields["password"]}))
        for _ in range(5):
            self.assertIn(b"401 Unauthorized", self.login("incorrect"))
        self.assertIn(b"429 Too Many Requests", self.login())
        app.LOGIN_FAILURES.clear()
        cookie = self.session()
        self.assertIn(b"Open issues", self.request(cookie=cookie))
        self.assertIn(b"403 Forbidden", self.request("/logout", {"csrf": "wrong"}, cookie=cookie))
        self.assertIn(b"303 See Other", self.request("/logout", {"csrf": app.CSRF_TOKEN}, cookie=cookie))
        self.assertIn(b"Location: /login", self.request(cookie=cookie))
        cookie = self.session()
        with patch.object(app.time, "monotonic", return_value=app.time.monotonic() + app.SESSION_TTL + 1):
            self.assertIn(b"Location: /login", self.request(cookie=cookie))

    def test_loopback_cookie_scope(self):
        self.request("/setup", self.fields)
        local = self.request("/login", host="127.0.0.1:8789")
        self.assertIn(b"Set-Cookie: gitgenie-login-loopback=", local)
        self.assertNotIn(b"; Secure;", local)
        nonce = re.search(rb"gitgenie-login-loopback=([A-Za-z0-9_-]+);", local)[1].decode()
        response = self.request("/login", {"nonce": nonce, "username": "admin", "password": self.fields["password"]},
                                cookie="gitgenie-login-loopback=" + nonce, host="127.0.0.1:8789")
        self.assertIn(b"Set-Cookie: gitgenie-loopback=", response)
        token = re.search(rb"gitgenie-loopback=([A-Za-z0-9_-]+);", response)[1].decode()
        self.assertIn(b"Open issues", self.request(cookie="gitgenie-loopback=" + token, host="127.0.0.1:8789"))
        self.assertIn(b"Location: /login", self.request(cookie="gitgenie-loopback=" + token, host="example.test"))
        proxied = self.request("/login", host="127.0.0.1:8789", forwarded="https")
        self.assertIn(b"Set-Cookie: __Host-gitgenie-login=", proxied)
        self.assertIn(b"; Secure; HttpOnly;", proxied)

    def test_lan_http_opt_in(self):
        host = "192.168.1.50:8789"
        peer = "192.168.1.22"
        self.assertIn(b"403 LAN HTTP", self.request(host=host, peer=peer))
        self.assertIn(b"403 LAN HTTP", self.request("/setup", self.fields, host=host, peer=peer))
        self.assertIn(b"200 OK", self.request("/health", host=host, peer=peer))
        with patch.object(app, "ALLOW_LAN_HTTP", True):
            self.assertIn(b"LAN HTTP is unencrypted", self.request(host=host, peer=peer))
            self.assertIn(b"403 LAN HTTP", self.request(host=host, peer="8.8.8.8"))
            self.assertIn(b"303 See Other", self.request("/setup", self.fields, host=host, peer=peer))
            page = self.request("/login", host=host, peer=peer)
            self.assertIn(b"LAN HTTP is unencrypted", page)
            self.assertIn(b"Set-Cookie: gitgenie-login-lan=", page)
            self.assertNotIn(b"; Secure;", page)
            nonce = re.search(rb"gitgenie-login-lan=([A-Za-z0-9_-]+);", page)[1].decode()
            response = self.request("/login", {"nonce": nonce, "username": "admin", "password": self.fields["password"]},
                                    cookie="gitgenie-login-lan=" + nonce, host=host, peer=peer)
            self.assertIn(b"303 See Other", response)
            token = re.search(rb"gitgenie-lan=([A-Za-z0-9_-]+);", response)[1].decode()
            self.assertIn(b"Open issues", self.request(cookie="gitgenie-lan=" + token, host=host, peer=peer))
            self.assertIn(b"Location: /login", self.request(cookie=app.SESSION_COOKIE + "=" + token, host=host, forwarded="https"))
            self.assertIn(b"Location: /login", self.request(cookie="gitgenie-loopback=" + token, host="localhost"))
            self.assertIn(b"403 LAN HTTP", self.request(cookie="gitgenie-lan=" + token, host=host, peer="8.8.8.8"))
            for authority in ("8.8.8.8:8789", "example.test", "100.64.0.1:8789"):
                self.assertIn(b"Set-Cookie: __Host-gitgenie-login=", self.request("/login", host=authority))
            self.assertIn(b"Set-Cookie: __Host-gitgenie-login=", self.request("/login", host=host, forwarded="https"))
            self.assertIn(b"303 See Other", self.request("/logout", {"csrf": app.CSRF_TOKEN},
                                                        cookie="gitgenie-lan=" + token, host=host, peer=peer))
            self.assertIn(b"Location: /login", self.request(cookie="gitgenie-lan=" + token, host=host, peer=peer))
        self.assertIn(b"403 LAN HTTP", self.request(host=host, peer=peer))

    def test_settings_and_password_rotation(self):
        self.request("/setup", self.fields)
        first = self.session()
        second = self.session()
        form = {"csrf": app.CSRF_TOKEN, "interval": "1800", "repos": "example/extra", "excluded": "example/ignore",
                "token": "new_test_token", "password": "new-dashboard-password", "confirm": "new-dashboard-password",
                "current_password": self.fields["password"]}
        self.assertIn(b"Location: /login", self.request("/settings"))
        self.assertNotIn(self.fields["token"].encode(), self.request("/settings", cookie=first))
        before = onboarding.CONFIG.read_bytes()
        self.assertIn(b"403 Forbidden", self.request("/settings", dict(form, csrf="wrong"), cookie=first))
        self.assertIn(b"Current password is incorrect", self.request("/settings", dict(form, current_password="bad"), cookie=first))
        self.check.side_effect = onboarding.SetupError("GitHub declined")
        failure = self.request("/settings", form, cookie=first)
        self.assertIn(b"GitHub declined", failure)
        self.assertNotIn(form["token"].encode(), failure)
        self.assertEqual(onboarding.CONFIG.read_bytes(), before)
        self.check.side_effect = None
        self.assertIn(b"Location: /login", self.request("/settings", form, cookie=first))
        self.assertEqual(app.INTERVAL, 1800)
        self.assertEqual(app.excluded_repositories(), {"example/ignore"})
        self.assertEqual(app.watched_repositories([], ["example/ignore", "example/keep"]), ["example/extra", "example/keep"])
        self.assertEqual(onboarding.CONFIG.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(form["password"].encode(), onboarding.CONFIG.read_bytes())
        self.assertIn(b"Location: /login", self.request(cookie=second))
        self.assertIn(b"Incorrect username or password", self.login())
        new = self.session(form["password"])
        page = self.request("/settings", cookie=new)
        self.assertIn(b"example/extra", page)
        self.assertIn(b"example/ignore", page)
        self.assertNotIn(form["token"].encode(), page)
        app.SETTINGS = None
        app.bootstrap()
        self.assertEqual(app.github_token(), "new_test_token")
        self.assertEqual(app.INTERVAL, 1800)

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

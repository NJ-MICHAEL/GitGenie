"""Single-user first-run configuration. Only the verifier and GitHub token persist."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import urllib.request
import urllib.error

ROOT = Path(__file__).resolve().parent
CONFIG = Path(os.getenv("DESK_CONFIG_DIR", "config")) / "settings.json"
CODE = secrets.token_urlsafe(12)


class SetupError(Exception):
    pass


def verifier(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password, bytes.fromhex(salt), 600000).hex()


def authenticate(settings, header):
    if not header.startswith("Basic ") or len(header) > 2048:
        return False
    try:
        user, _, password = base64.b64decode(header[6:], validate=True).partition(b":")
    except ValueError:
        return False
    return user == b"admin" and hmac.compare_digest(
        settings["verifier"], verifier(password, settings["salt"])
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def check_github(user, token):
    api = urllib.request.build_opener(NoRedirect)
    try:
        for path in ("/user", "/users/" + user):
            request = urllib.request.Request("https://api.github.com" + path, headers={
                "Authorization": "Bearer " + token, "User-Agent": "GenieDesk",
                "Accept": "application/vnd.github+json"
            })
            with api.open(request, timeout=10) as response:
                login = json.load(response)["login"]
                if path != "/user" and login.casefold() != user.casefold():
                    raise SetupError("Check the GitHub username.")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise SetupError("GitHub rejected the token. Check its value and expiration.") from None
        if exc.code == 404:
            raise SetupError("GitHub could not find that username.") from None
        raise SetupError("GitHub declined the request. Check API limits and try again.") from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise SetupError("Could not verify GitHub access. Check connectivity and try again.") from None


def prepare(fields):
    def field(key):
        return fields.get(key, [""])[0]

    if not hmac.compare_digest(field("code").strip().encode(), CODE.encode()):
        raise SetupError("Check the setup code in the latest container logs.")
    user = field("user").strip()
    token = field("token").strip()
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?", user):
        raise SetupError("Enter a GitHub username without the @ sign.")
    if not re.fullmatch(r"[a-zA-Z0-9_]{10,255}", token):
        raise SetupError("Enter a valid GitHub token.")
    repos = list(dict.fromkeys(r.strip() for r in field("repos").split(",") if r.strip()))
    if any(not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", r)
           or r.split("/")[1] in (".", "..") for r in repos):
        raise SetupError("Use owner/repository for each extra repository.")
    if field("interval") not in ("1800", "3600", "14400", "43200", "86400"):
        raise SetupError("Choose a sync interval.")
    password = field("password")
    if not 12 <= len(password) <= 128 or password == token or not password.strip():
        raise SetupError("Choose a separate password of 12 to 128 characters.")
    if password != field("confirm"):
        raise SetupError("The two dashboard passwords must match.")
    check_github(user, token)
    salt = secrets.token_hex(16)
    return dict(user=user, token=token, repos=",".join(repos), interval=int(field("interval")),
                salt=salt, verifier=verifier(password.encode(), salt))


def persist(settings):
    CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=CONFIG.parent) as tmp:
        json.dump(settings, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, CONFIG)  # atomic, refuses to replace another configuration

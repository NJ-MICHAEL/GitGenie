import os
import onboarding as setup
import json
import sqlite3
from contextlib import closing, contextmanager
import threading
import secrets
import urllib.request
import urllib.error
import urllib.parse
import time
from html import escape
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base64
import hashlib
import ipaddress
from http.cookies import SimpleCookie, CookieError
import re
from pathlib import Path

USER = os.getenv("GITHUB_USER", "").strip()
INTERVAL = max(300, int(os.getenv("SYNC_INTERVAL", "14400")))
DB = str(Path(os.getenv("DATA_DIR", "data")) / "geniedesk.db")
APP_ICON = Path(__file__).with_name("icon.svg").read_bytes()
TOKEN_FILE = os.getenv("GITHUB_TOKEN_FILE", "secrets/github_token")
PASSWORD_FILE = os.getenv("DESK_PASSWORD_FILE", "secrets/desk_password")
AUTH = os.getenv("DESK_AUTH", "on")
BIND = os.getenv("DESK_BIND", "127.0.0.1")
PORT = int(os.getenv("DESK_PORT", "8789"))
ALLOW_LAN_HTTP = os.getenv("GITGENIE_ALLOW_LAN_HTTP", "false").lower() == "true"
LAN_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
LAN_WARNING = "LAN HTTP is unencrypted. Use only on a trusted private network; HTTPS is recommended."


SETTINGS = None
PENDING = False
SETUP_LOCK = threading.Lock()
SESSION_LOCK = threading.RLock()
SESSIONS = {}
LOGIN_FAILURES = []
SESSION_TTL = 12 * 60 * 60
SESSION_COOKIE = "__Host-gitgenie"
LOGIN_COOKIE = "__Host-gitgenie-login"


def cookie_value(header, name):
    try:
        cookies = SimpleCookie(header)
        value = cookies[name].value if name in cookies else ""
    except CookieError:
        return ""
    return value if re.fullmatch(r"[A-Za-z0-9_-]{43}", value) else ""


def cookie_header(name, token, age, secure=True):
    return f"{name}={token}; Path=/; Max-Age={age}; " + ("Secure; " if secure else "") + "HttpOnly; SameSite=Strict"


def session_key(token, scope=SESSION_COOKIE):
    return hashlib.sha256((scope + ":" + token).encode()).hexdigest()


def valid_session(token, scope=SESSION_COOKIE):
    with SESSION_LOCK:
        return bool(token and SESSIONS.get(session_key(token, scope), 0) > time.monotonic())


def start_session(scope=SESSION_COOKIE):
    with SESSION_LOCK:
        current = time.monotonic()
        for key in list(SESSIONS):
            if SESSIONS[key] <= current:
                del SESSIONS[key]
        while len(SESSIONS) >= 128:
            del SESSIONS[min(SESSIONS, key=SESSIONS.get)]
        token = secrets.token_urlsafe(32)
        SESSIONS[session_key(token, scope)] = current + SESSION_TTL
        return token


def verify_login(user, password):
    with SESSION_LOCK:
        current = time.monotonic()
        LOGIN_FAILURES[:] = [t for t in LOGIN_FAILURES if current - t < 60]
        if len(LOGIN_FAILURES) >= 5:
            return "limited"
        if user == "admin" and setup.password_matches(SETTINGS, password):
            LOGIN_FAILURES.clear()
            return "ok"
        LOGIN_FAILURES.append(current)
        return "invalid"


def excluded_repositories():
    return {r.strip().casefold() for r in (SETTINGS or {}).get("excluded", "").split(",") if r.strip()}



def validate_config():
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?", USER):
        raise ValueError("Set GITHUB_USER to your GitHub username")
    if AUTH not in ("on", "off"):
        raise ValueError("DESK_AUTH must be on or off")
    if AUTH == "on" and len(Path(PASSWORD_FILE).read_bytes().strip()) < 12:
        raise ValueError("Set a dashboard password of at least 12 bytes")
    for repo in os.getenv("EXTRA_RELEASE_REPOS", "").split(","):
        if repo.strip() and not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo.strip()):
            raise ValueError("Use owner/repository for each extra repository")
    github_token()


SYNC_WAKE = threading.Event()
SYNC_LOCK = threading.Lock()
SYNC_STATE = "Starting"
SYNC_READY_AT = 0
CSRF_TOKEN = secrets.token_urlsafe(32)

def request_sync():
    global SYNC_STATE

    with SYNC_LOCK:
        if SYNC_STATE != "Idle":
            return "busy"

        if time.monotonic() < SYNC_READY_AT:
            return "cooldown"

        SYNC_STATE = "Queued"
        SYNC_WAKE.set()
        print("Manual synchronization requested", flush=True)
        return "queued"


def github_token():
    if SETTINGS is not None:
        return SETTINGS["token"]
    with open(TOKEN_FILE, encoding="utf-8") as file:
        token = file.read().strip()

    if not token:
        raise RuntimeError("GitHub token file is empty")

    return token


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

@contextmanager
def connect():
    with closing(sqlite3.connect(DB, timeout=15)) as db, db:
        yield db

def initialize():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS release_watch (
                repo TEXT PRIMARY KEY,
                baseline TEXT NOT NULL,
                checked TEXT NOT NULL,
                latest TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS release_items (
                id INTEGER PRIMARY KEY,
                repo TEXT NOT NULL,
                payload TEXT NOT NULL,
                seen INTEGER NOT NULL DEFAULT 1
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS issue_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                issue_id INTEGER NOT NULL,
                repo TEXT NOT NULL,
                number INTEGER NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                old_state TEXT NOT NULL,
                new_state TEXT NOT NULL,
                detected TEXT NOT NULL,
                seen INTEGER NOT NULL DEFAULT 0
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS comment_reads (
                issue_id INTEGER NOT NULL,
                comment_id INTEGER NOT NULL,
                PRIMARY KEY (issue_id, comment_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS cache (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

def save(values):
    with connect() as db:
        db.executemany(
            "INSERT OR REPLACE INTO cache VALUES (?, ?)",
            [(k, json.dumps(v)) for k, v in values.items()]
        )

def load():
    with connect() as db:
        return {
            k: json.loads(v)
            for k, v in db.execute("SELECT key,value FROM cache")
        }


def fetch_comments(issue):
    if not issue["comments"]:
        return []

    repo = urllib.parse.quote(issue["repo"], safe="/")
    number = int(issue["number"])
    comments = []

    for page in range(1, 101):
        url = (
            f"https://api.github.com/repos/{repo}/issues/"
            f"{number}/comments?per_page=100&page={page}"
        )

        request = urllib.request.Request(
            url,
            headers={
                "Authorization": "Bearer " + github_token(),
                "User-Agent": "GitGenie/0.4.1",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"
            }
        )

        with urllib.request.urlopen(
            request, timeout=30
        ) as response:
            batch = json.load(response)

        if not isinstance(batch, list):
            raise RuntimeError("Unexpected GitHub comment response")

        for item in batch:
            user = item.get("user") or {}
            login = user.get("login", "ghost")

            bot = (
                user.get("type") == "Bot"
                or login.lower().endswith("[bot]")
            )

            comments.append({
                "id": int(item["id"]),
                "author": login,
                "association": item.get(
                    "author_association", "NONE"
                ),
                "created": item["created_at"],
                "updated": item["updated_at"],
                "body": (item.get("body") or "")[:800],
                "bot": bot,
                "self": login.casefold() == USER.casefold()
            })

        if len(batch) < 100:
            break

    else:
        raise RuntimeError("Comment pagination limit reached")

    unique = {c["id"]: c for c in comments}

    return sorted(
        unique.values(),
        key=lambda c: (c["created"], c["id"])
    )


def external_comments(issue):
    return [
        c for c in issue.get("discussion", [])
        if not c["bot"] and not c["self"]
    ]


def unread_comments(issue, reads):
    return [
        c for c in external_comments(issue)
        if (issue["id"], c["id"]) not in reads
    ]


def get_read_ids():
    with connect() as db:
        return set(db.execute(
            "SELECT issue_id, comment_id FROM comment_reads"
        ).fetchall())


def save_comment_snapshot(issues, maintainer=None):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")

        initialized = db.execute(
            "SELECT value FROM cache "
            "WHERE key='comment_tracking_initialized'"
        ).fetchone()

        if initialized is None:
            baseline = [
                (i["id"], c["id"])
                for i in issues
                for c in external_comments(i)
            ]

            db.executemany(
                "INSERT OR IGNORE INTO comment_reads VALUES (?, ?)",
                baseline
            )

            print(
                f"Initial comment baseline: {len(baseline)} replies",
                flush=True
            )

        # Existing installations discover historical incoming discussions on upgrade.
        # Establish their baseline once without changing read receipts for submitted issues.
        if maintainer is not None and not db.execute(
            "SELECT 1 FROM cache WHERE key='maintainer'"
        ).fetchone():
            db.executemany(
                "INSERT OR IGNORE INTO comment_reads VALUES (?, ?)",
                [(i["id"], c["id"]) for i in issues if i.get("incoming")
                 for c in external_comments(i)]
            )

        changes = record_state_changes(db, issues)

        if changes:
            print(
                f"Issue status changes detected: {changes}",
                flush=True
            )

        values = {
            "issues": issues,
            "last_sync": now(),
            "error": "",
            "comment_tracking_initialized": True
        }

        if maintainer is not None:
            values["maintainer"] = maintainer
        db.executemany(
            "INSERT OR REPLACE INTO cache VALUES (?, ?)",
            [(k, json.dumps(v)) for k, v in values.items()]
        )


def mark_comments_read(issue_id, comment_ids):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")

        row = db.execute(
            "SELECT value FROM cache WHERE key='issues'"
        ).fetchone()

        if not row:
            return False

        issue = next(
            (
                i for i in json.loads(row[0])
                if i["id"] == issue_id
            ),
            None
        )

        if issue is None:
            return False

        allowed = {
            c["id"] for c in external_comments(issue)
        }

        selected = set(comment_ids) & allowed

        if not selected:
            return False

        db.executemany(
            "INSERT OR IGNORE INTO comment_reads VALUES (?, ?)",
            [(issue_id, cid) for cid in selected]
        )

    return True


def render_discussion(issue, reads):
    human = [
        c for c in issue.get("discussion", [])
        if not c["bot"]
    ]

    unread = unread_comments(issue, reads)

    if not human:
        return ""

    latest = human[-1]

    roles = {
        "OWNER": "Repository owner",
        "MEMBER": "Organization member",
        "COLLABORATOR": "Collaborator",
        "CONTRIBUTOR": "Contributor",
        "FIRST_TIME_CONTRIBUTOR": "First-time contributor",
        "FIRST_TIMER": "First-time commenter"
    }

    parts = ['<div class="discussion">']

    if unread:
        parts.append(
            f'<span class="unread-tag">'
            f'{len(unread)} unread '
            f'{"reply" if len(unread) == 1 else "replies"}'
            '</span>'
        )

    if issue["state"] == "open" and not latest["self"]:
        parts.append(
            '<span class="reply-needed">'
            'Possible reply needed</span>'
        )

    parts.append(
        '<details'
        + (' open' if unread else '')
        + '><summary>Recent discussion</summary>'
    )

    for comment in reversed(human[-3:]):
        author = (
            "You" if comment["self"]
            else "@" + comment["author"]
        )

        role = roles.get(
            comment["association"],
            "GitHub user"
        )

        if comment["self"]:
            role = "Repository maintainer" if issue.get("incoming") else "Issue author"

        body = escape(comment["body"])

        if len(comment["body"]) == 800:
            body += "…"

        parts.append(
            '<div class="comment">'
            f'<strong>{escape(author)}</strong>'
            f'<span class="comment-role">{escape(role)}</span>'
            f'<div class="meta">{comment["created"][:10]}</div>'
            f'<div class="comment-body">{body}</div>'
        )

        if issue["url"].startswith("https://github.com/"):
            url = issue["url"] + "#issuecomment-" + str(comment["id"])

            parts.append(
                f'<a class="comment-link" href="{escape(url)}" '
                'target="_blank" rel="noopener noreferrer">'
                'View comment on GitHub ↗</a>'
            )

        parts.append('</div>')

    parts.append('</details>')

    if unread:
        ids = ",".join(
            str(c["id"]) for c in unread[:100]
        )

        parts.append(
            '<form class="read-form" method="post" action="/read">'
            f'<input type="hidden" name="csrf" value="{CSRF_TOKEN}">'
            f'<input type="hidden" name="issue" value="{issue["id"]}">'
            f'<input type="hidden" name="ids" value="{ids}">'
            '<button class="read-button" type="submit">'
            '✓ Mark as Read</button></form>'
        )

    parts.append('</div>')

    return "".join(parts)



def record_state_changes(db, issues):
    row = db.execute(
        "SELECT value FROM cache WHERE key='issues'"
    ).fetchone()

    if not row:
        return 0

    previous = {
        i["id"]: i
        for i in json.loads(row[0])
    }

    changes = []

    for issue in issues:
        old = previous.get(issue["id"])

        if not old:
            continue

        before = old["state"]
        after = issue["state"]

        if (
            before == after
            or before not in ("open", "closed")
            or after not in ("open", "closed")
        ):
            continue

        changes.append((
            issue["id"],
            issue["repo"],
            issue["number"],
            issue["title"],
            issue["url"],
            before,
            after,
            now()
        ))

    db.executemany("""
        INSERT INTO issue_events (
            issue_id, repo, number, title, url,
            old_state, new_state, detected
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, changes)

    return len(changes)


def get_issue_events():
    with connect() as db:
        db.row_factory = sqlite3.Row

        unread = db.execute(
            "SELECT COUNT(*) FROM issue_events WHERE seen=0"
        ).fetchone()[0]

        events = db.execute("""
            SELECT * FROM issue_events
            ORDER BY seen ASC, id DESC
            LIMIT 20
        """).fetchall()

    return unread, events


def mark_event_read(event_id):
    with connect() as db:
        db.execute(
            "UPDATE issue_events SET seen=1 WHERE id=?",
            (event_id,)
        )


def render_issue_events(unread, events):
    parts = [
        '<details class="activity-panel"'
        + (' open' if unread else '')
        + '>',
        f'<summary>Issue activity · {unread} unread</summary>'
    ]

    if not events:
        parts.append(
            '<p class="muted">No issue status changes '
            'detected since tracking was enabled.</p>'
        )

    for event in events:
        closed = event["new_state"] == "closed"

        label = (
            "Issue closed" if closed
            else "Issue reopened"
        )

        status = "closed" if closed else "open"
        url = event["url"]

        if not url.startswith("https://github.com/"):
            url = "#"

        parts.append(
            '<div class="activity-event">'
            f'<strong class="{status}">● {label}</strong>'
        )

        if not event["seen"]:
            parts.append(
                '<span class="unread-tag">New</span>'
            )

        parts.append(
            '<div class="issue">'
            f'<a href="{escape(url)}" target="_blank" '
            'rel="noopener noreferrer">'
            f'#{event["number"]} · '
            f'{escape(event["title"])} ↗</a></div>'
            f'<div class="meta">{escape(event["repo"])}'
            f' · Detected {escape(event["detected"][:10])}'
            '</div>'
        )

        if not event["seen"]:
            parts.append(
                '<form class="read-form" '
                'method="post" action="/event-read">'
                f'<input type="hidden" name="csrf" '
                f'value="{CSRF_TOKEN}">'
                f'<input type="hidden" name="event" '
                f'value="{event["id"]}">'
                '<button class="read-button" type="submit">'
                '✓ Mark as Read</button></form>'
            )

        parts.append('</div>')

    if unread > 20:
        parts.append(
            '<p class="muted">Additional unread events '
            'will appear as earlier events are marked read.</p>'
        )

    parts.append('</details>')

    return "".join(parts)



def watched_repositories(issues, owned=()):
    repos = {i["repo"] for i in issues} | set(owned)

    extra = os.getenv(
        "EXTRA_RELEASE_REPOS",
        ""
    )

    repos.update(
        r.strip() for r in extra.split(",")
        if r.strip()
    )

    with connect() as db:
        repos.update(
            row[0] for row in db.execute(
                "SELECT repo FROM release_watch"
            )
        )

    return sorted((r for r in repos if r.casefold() not in excluded_repositories()), key=str.casefold)


def fetch_releases(repo):
    path = urllib.parse.quote(repo, safe="/")

    request = urllib.request.Request(
        f"https://api.github.com/repos/{path}/releases"
        "?per_page=30",
        headers={
            "Authorization": "Bearer " + github_token(),
            "User-Agent": "GitGenie/0.4.1",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"
        }
    )

    with urllib.request.urlopen(
        request, timeout=30
    ) as response:
        data = json.load(response)

    if not isinstance(data, list):
        raise RuntimeError("Invalid GitHub release response")

    releases = []

    for item in data:
        if item.get("draft") or not item.get("published_at"):
            continue

        releases.append({
            "id": int(item["id"]),
            "repo": repo,
            "tag": item["tag_name"],
            "name": item.get("name") or item["tag_name"],
            "published": item["published_at"],
            "prerelease": bool(item.get("prerelease")),
            "url": item["html_url"],
            "body": (item.get("body") or "")[:1000]
        })

    return sorted(
        releases,
        key=lambda r: (r["published"], r["id"]),
        reverse=True
    )


def record_releases(repo, releases, checked):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")

        row = db.execute(
            "SELECT baseline FROM release_watch WHERE repo=?",
            (repo,)
        ).fetchone()

        initial = row is None
        baseline = checked if initial else row[0]
        count = 0

        for release in releases:
            published = datetime.fromisoformat(
                release["published"].replace("Z", "+00:00")
            )

            started = datetime.fromisoformat(
                baseline.replace("Z", "+00:00")
            )

            seen = int(initial or published < started)

            result = db.execute("""
                INSERT OR IGNORE INTO release_items
                (id, repo, payload, seen)
                VALUES (?, ?, ?, ?)
            """, (
                release["id"],
                repo,
                json.dumps(release),
                seen
            ))

            if result.rowcount and not seen:
                count += 1

        latest = releases[0] if releases else None

        db.execute("""
            INSERT INTO release_watch
            (repo, baseline, checked, latest)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(repo) DO UPDATE SET
                checked=excluded.checked,
                latest=excluded.latest
        """, (
            repo,
            baseline,
            checked,
            json.dumps(latest)
        ))

    return count


def sync_releases(issues, owned=()):
    repos = watched_repositories(issues, owned)
    total = 0
    warnings = []

    print(
        f"Checking releases across {len(repos)} repositories...",
        flush=True
    )

    for repo in repos:
        try:
            releases = fetch_releases(repo)

        except urllib.error.HTTPError as error:
            if error.code == 404:
                warnings.append(
                    f"{repo}: repository unavailable"
                )
                continue

            raise

        count = record_releases(repo, releases, now())
        total += count

        print(
            f"Release check: {repo}: "
            f"{len(releases)} recent releases, {count} new",
            flush=True
        )

    save({
        "release_error": "; ".join(warnings),
        "release_last_sync": now()
    })

    print(
        f"Release sync complete: {total} new releases",
        flush=True
    )


def release_dashboard():
    excluded = sorted(excluded_repositories())
    condition = " AND lower(repo) NOT IN (" + ",".join("?" for _ in excluded) + ")" if excluded else ""
    with connect() as db:
        watched = [(repo, checked, json.loads(latest))
                   for repo, checked, latest in db.execute(
                       "SELECT repo, checked, latest FROM release_watch WHERE 1=1" + condition +
                       " ORDER BY repo COLLATE NOCASE", excluded)]
        unread = db.execute("SELECT COUNT(*) FROM release_items WHERE seen=0" + condition,
                            excluded).fetchone()[0]
        events = [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM release_items WHERE seen=0" + condition +
            " ORDER BY id DESC LIMIT 30", excluded)]
    return unread, watched, events


def mark_release_read(release_id):
    with connect() as db:
        db.execute(
            "UPDATE release_items SET seen=1 WHERE id=?",
            (release_id,)
        )


def render_release(release, unread=False):
    url = release["url"]

    if not url.startswith("https://github.com/"):
        url = "#"

    kind = (
        "Prerelease" if release["prerelease"]
        else "Release"
    )

    parts = ['<div class="activity-event">']

    if unread:
        parts.append(
            '<span class="unread-tag">New release</span>'
        )

    parts.append(
        f'<div class="issue">'
        f'<a href="{escape(url)}" target="_blank" '
        'rel="noopener noreferrer">'
        f'{escape(release["repo"])} · '
        f'{escape(release["tag"])} ↗</a></div>'
        f'<div class="meta">{kind} · Published '
        f'{escape(release["published"][:10])}</div>'
    )

    if release["body"]:
        parts.append(
            '<details><summary>Release notes</summary>'
            f'<div class="comment-body">'
            f'{escape(release["body"])}</div>'
            '<a class="comment-link" '
            f'href="{escape(url)}" target="_blank" '
            'rel="noopener noreferrer">'
            'Full release notes on GitHub ↗</a>'
            '</details>'
        )

    if unread:
        parts.append(
            '<form class="read-form" '
            'method="post" action="/release-read">'
            f'<input type="hidden" name="csrf" '
            f'value="{CSRF_TOKEN}">'
            f'<input type="hidden" name="release" '
            f'value="{release["id"]}">'
            '<button class="read-button" type="submit">'
            '✓ Mark as Read</button></form>'
        )

    parts.append('</div>')

    return "".join(parts)


def render_release_panel(unread, watched, events, cache):
    parts = [
        '<details class="activity-panel"'
        + (' open' if unread else '')
        + '>',
        f'<summary>Repository releases · {unread} unread'
        f' · {len(watched)} repositories</summary>'
    ]

    if cache.get("release_error"):
        parts.append(
            '<div class="warning">'
            + escape(cache["release_error"])
            + '</div>'
        )

    if not watched:
        parts.append(
            '<p class="muted">Initial release scan pending.</p>'
        )

    if events:
        parts.append('<h2>New releases</h2>')

        for release in events:
            parts.append(render_release(release, True))

    if watched:
        parts.append('<h2>Latest published releases</h2>')

    for repo, checked, release in watched:
        if release:
            parts.append(render_release(release))

        else:
            parts.append(
                '<div class="activity-event">'
                f'<strong>{escape(repo)}</strong>'
                '<div class="meta">'
                'No published GitHub releases found'
                '</div></div>'
            )

    parts.append(
        '<p class="muted">Last release scan: '
        + escape(cache.get("release_last_sync", "Pending"))
        + '</p></details>'
    )

    return "".join(parts)


def github_get(path, params):
    request = urllib.request.Request(
        "https://api.github.com" + path + "?" + urllib.parse.urlencode(params),
        headers={
            "User-Agent": "GitGenie/0.4.1",
            "Authorization": "Bearer " + github_token(),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"
        }
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        value = json.load(response)
        if path == "/search/issues":
            print("GitHub search API: limit=" + str(response.headers.get("X-RateLimit-Limit")) +
                  ", remaining=" + str(response.headers.get("X-RateLimit-Remaining")), flush=True)
        return value


def discover_owned_repositories():
    repos = {}
    for page in range(1, 101):
        batch = github_get("/users/" + urllib.parse.quote(USER, safe="") + "/repos", {
            "type": "owner", "sort": "full_name", "per_page": 100, "page": page
        })
        if not isinstance(batch, list):
            raise RuntimeError("Invalid repository response")
        for repo in batch:
            name = repo["full_name"]
            if (repo.get("private") is False and
                    name.split("/", 1)[0].casefold() == USER.casefold() and
                    re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", name)):
                repos[name.casefold()] = {"name": name, "archived": bool(repo.get("archived"))}
        if len(batch) < 100:
            return sorted(repos.values(), key=lambda r: r["name"].casefold())
    raise RuntimeError("Owned repository pagination limit reached")


def search_items(query):
    unique = {}
    expected = None
    for page in range(1, 11):
        result = github_get("/search/issues", {
            "q": query, "sort": "updated", "order": "desc", "per_page": 100, "page": page
        })
        total = result["total_count"]
        if result["incomplete_results"] or total > 1000 or (expected is not None and total != expected):
            raise RuntimeError("Incomplete GitHub search; cached data retained")
        expected = total
        for item in result["items"]:
            unique[item["id"]] = item
        if len(result["items"]) < 100:
            break
    if len(unique) != expected:
        raise RuntimeError("GitHub results changed during search; retry pending")
    return list(unique.values())


def issue_record(item, incoming=False):
    return {
        "id": item["id"], "number": item["number"], "title": item["title"],
        "repo": item["repository_url"].split("/repos/")[-1],
        "state": item["state"], "url": item["html_url"],
        "created": item["created_at"], "updated": item["updated_at"],
        "comments": item["comments"], "labels": [x["name"] for x in item["labels"]],
        "author": (item.get("user") or {}).get("login", "ghost" if incoming else USER),
        "incoming": incoming
    }


def synchronize():
    owned = discover_owned_repositories()
    owned_names = {r["name"].casefold() for r in owned} - excluded_repositories()
    submitted = search_items(f"is:issue is:public author:{USER}")
    issues = {item["id"]: issue_record(item) for item in submitted}
    pulls = []
    if owned_names:
        for item in search_items(f"is:issue is:public user:{USER} -author:{USER}"):
            issue = issue_record(item, incoming=True)
            if issue["repo"].casefold() in owned_names and issue["author"].casefold() != USER.casefold():
                issues.setdefault(issue["id"], issue)
        for item in search_items(f"is:pr is:public user:{USER}"):
            pr = issue_record(item, incoming=True)
            if pr["repo"].casefold() in owned_names:
                pr["merged"] = bool((item.get("pull_request") or {}).get("merged_at"))
                pulls.append(pr)
    issues = list(issues.values())
    maintainer = {"repositories": owned, "pull_requests": pulls, "last_sync": now()}

    print("Checking issue discussions...", flush=True)

    for issue in issues:
        issue["discussion"] = fetch_comments(issue)

    save_comment_snapshot(issues, maintainer)
    sync_releases(issues, [r["name"] for r in owned])
    print(f"Maintainer sync complete: {len(owned)} repositories, "
          f"{sum(i.get('incoming', False) for i in issues)} incoming issues, "
          f"{len(pulls)} pull requests", flush=True)

    reads = get_read_ids()

    unread_count = sum(
        len(unread_comments(i, reads)) for i in issues
    )

    print(
        f"Discussion sync complete: {unread_count} unread replies",
        flush=True
    )

    opened = sum(i["state"] == "open" for i in issues)
    print(f"Sync complete: {opened} open, "
          f"{len(issues)-opened} closed", flush=True)

def worker():
    global SYNC_STATE, SYNC_READY_AT

    while True:
        with SYNC_LOCK:
            SYNC_WAKE.clear()
            SYNC_STATE = "Synchronizing"

        delay = 60

        try:
            synchronize()

        except Exception as error:
            delay = 300

            if isinstance(error, urllib.error.HTTPError):
                if error.code in (403, 429):
                    retry = error.headers.get("Retry-After", "")

                    if retry.isdigit():
                        delay = max(delay, int(retry))

                    if error.headers.get("X-RateLimit-Remaining") == "0":
                        reset = error.headers.get("X-RateLimit-Reset", "")

                        if reset.isdigit():
                            delay = max(
                                delay,
                                int(reset) - time.time() + 5
                            )

            message = f"GitHub HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else type(error).__name__
            save({"error": message})
            print(f"Sync error: {message}", flush=True)

        finally:
            with SYNC_LOCK:
                SYNC_READY_AT = time.monotonic() + delay
                SYNC_STATE = "Idle"

        SYNC_WAKE.wait(max(INTERVAL, delay))

CSS = """
:root{color-scheme:light dark;--bg:#f7f5fb;--card:#fff;--accent:#7634aa;--gold:#ffd990;
--text:#261934;--muted:#695c77;--border:#e4dded;
--green:#16834b;--purple:#8250df}
@media(prefers-color-scheme:dark){
:root{--bg:#130f1e;--card:#20192e;--text:#f6efff;--accent:#dbadff;
--muted:#bfb1cf;--border:#3e3152;--green:#3fb950;
--purple:#bc8cff}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
font:15px system-ui,sans-serif}
main{max-width:1200px;margin:auto;padding:28px}
header{display:flex;justify-content:space-between;
align-items:center;flex-wrap:wrap;gap:15px;
background:linear-gradient(110deg,#1c1138,#3f1d59 70%,#54244f);
padding:22px 26px;border-radius:20px;color:white}
header small,header .muted{color:#e9d9fa}
header h1{letter-spacing:-1.1px;line-height:1.2}
header h1 span{color:var(--gold)}
header small{display:block;margin-top:5px}
h1{font-size:30px;margin:0}
.brand{display:flex;align-items:center;gap:15px}
.brand img{width:76px;height:76px;
border-radius:15px;flex-shrink:0}
@media(max-width:600px){
header{padding:16px;gap:12px}
.brand img{width:56px;height:56px}
.brand h1{font-size:25px}}
h2{font-size:18px;margin:28px 0 12px}
small,.muted{color:var(--muted)}
article{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:20px}
.desk{display:grid;grid-template-columns:220px minmax(0,1fr);gap:36px;margin-top:30px}
.desk nav{display:flex;flex-direction:column;gap:5px}
.desk nav a{display:flex;align-items:center;justify-content:space-between;gap:10px;
padding:12px 14px;border-radius:10px;font-weight:550;font-size:14px}
.desk nav a:hover{background:var(--card);text-decoration:none}
.desk nav a[aria-current]{background:var(--accent);color:var(--bg)}
.desk nav b{font-size:13px;font-variant-numeric:tabular-nums}
.desk nav .badge{background:#ffdc94;color:#451c43;border-radius:20px;padding:2px 8px}
.desk nav a:nth-child(5){margin-top:20px}
.inbox{min-width:0;overflow-wrap:anywhere}
.inbox>h2{font-size:27px;letter-spacing:-.7px;margin:4px 0 16px}
.inbox h3{font-size:15px;margin:26px 0 10px}
.inbox h3 small{margin-left:6px}
.inbox article .issue{margin-top:6px;font-size:18px}
.inbox article>span:first-child{font-size:13px;font-weight:650}
.inbox .label{background:var(--bg);margin-top:12px}
.inbox #issues{margin:12px 0}
.inbox select,.inbox input{min-width:0;max-width:100%}
.inbox input{flex-basis:220px}
.inbox select{max-width:min(100%,205px)}
.inbox #issues button{background:var(--accent);color:var(--bg);font-weight:600}
.inbox .warning{margin-bottom:18px}
.inbox .reply-needed{color:var(--accent)}
header .syncbar{margin:0;flex-wrap:wrap}
header .syncbar strong{font-size:13px}
header .sync-button{background:var(--gold);border:0;color:#381847}
header .sync-button:hover{background:#fff0bd}
footer{text-align:center}
.account-actions{display:flex;align-items:center;justify-content:flex-end;gap:14px;margin-top:12px}
.account-actions a{color:var(--accent);font-weight:600}
.account-actions form{margin:0}

@media(max-width:820px){
.desk{grid-template-columns:minmax(0,1fr);gap:20px;margin-top:16px}
.desk nav{display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr))}
.desk nav a{padding:10px 8px;background:var(--card);font-size:13px;gap:4px}
.desk nav a:nth-child(5){margin-top:0}
.inbox input{flex-basis:100%}
.inbox select{flex:1;min-width:0}
header .syncbar{width:100%;justify-content:space-between}
header .syncbar small{font-size:11px}
}
article{margin:8px 0}
a{color:inherit;text-decoration:none}
a:hover{text-decoration:underline}
.issue{font-size:16px;font-weight:650}
.open{color:var(--green)}
.closed{color:var(--purple)}
.meta{color:var(--muted);font-size:13px;margin-top:9px}
.label{display:inline-block;border:1px solid var(--border);
border-radius:12px;font-size:11px;padding:3px 8px;margin:5px 4px 0 0}
form{display:flex;flex-wrap:wrap;gap:8px;margin:20px 0}
input,select,button{background:var(--card);color:var(--text);
border:1px solid var(--border);border-radius:8px;
padding:11px;font:inherit}
input{flex:1;min-width:180px}
button{cursor:pointer}

.repository-row{
display:flex;
justify-content:space-between;
align-items:center;
flex-wrap:wrap;
gap:8px;
padding:14px 0;
border-top:1px solid var(--border)
}
.repository-row:hover{
color:var(--accent);
text-decoration:none
}
#issues,#repositories,#issue-activity,#repository-releases{
scroll-margin-top:20px
}
.activity-panel{background:var(--card);
border:1px solid var(--border);border-radius:12px;
padding:18px;margin:15px 0}
.activity-panel summary{font-size:15px;color:var(--text)}
.activity-event{border-top:1px solid var(--border);
padding:15px 0;margin-top:12px}
.activity-event .unread-tag{margin-left:10px}
.activity-event .issue{margin-top:5px}
.discussion{border-top:1px solid var(--border);
margin-top:14px;padding-top:12px}
.unread-tag,.reply-needed{display:inline-block;
font-size:12px;font-weight:650;padding:5px 9px;
border-radius:8px;margin:0 6px 8px 0}
.unread-tag{background:#77399e;color:white}
.reply-needed{border:1px solid #d29922;
color:#d29922}
details{margin:7px 0}
summary{cursor:pointer;font-size:13px;
font-weight:600;color:var(--muted)}
.comment{margin:10px 0;padding:12px;
border:1px solid var(--border);border-radius:8px;
background:var(--bg);font-size:13px}
.comment-role{font-size:11px;color:var(--muted);
margin-left:8px}
.comment-body{margin:8px 0;white-space:pre-wrap;
overflow-wrap:anywhere;line-height:1.5}
.comment-link{color:var(--accent);font-size:12px}
.read-form{margin:8px 0 0}
.read-button{font-size:12px;padding:7px 12px}
.syncbar{display:flex;align-items:center;
gap:14px;flex-wrap:wrap;margin-top:12px}
.syncbar form{margin:0}
.sync-button{background:#7134a5;color:white;
border-color:#7134a5;font-weight:650}
.sync-button:hover{background:#592584}
.warning{padding:15px;border:1px solid #d29922;border-radius:8px}
footer{margin-top:30px;color:var(--muted);font-size:12px}
@media(max-width:600px){main{padding:15px}}
"""

def target_panel(panel, anchor, force_open=False):
    old = '<details class="activity-panel"'
    new = f'<details id="{anchor}" class="activity-panel"'

    panel = panel.replace(old, new, 1)

    if force_open:
        panel = panel.replace(
            new + ">", new + " open>", 1
        )

    return panel


def render(params):
    with SYNC_LOCK:
        sync_state = SYNC_STATE
        cooldown = max(
            0,
            int(SYNC_READY_AT - time.monotonic() + 0.999)
        )

    active = sync_state != "Idle"
    cache = load()

    issues = [i for i in cache.get("issues", []) if not i.get("incoming") or i["repo"].casefold() not in excluded_repositories()]
    unread_events, issue_events = get_issue_events()

    unread_releases, watched, release_events = (
        release_dashboard()
    )
    reads = get_read_ids()

    unread_count = sum(
        len(unread_comments(i, reads)) for i in issues
    )
    opened = [i for i in issues if i["state"] == "open"]
    closed = [i for i in issues if i["state"] == "closed"]

    state = params.get("state", ["open"])[0]
    repo = params.get("repo", [""])[0]
    query = params.get("q", [""])[0]
    maintainer = cache.get("maintainer", {})
    owned = {r["name"]: r for r in maintainer.get("repositories", [])}
    pulls = [p for p in maintainer.get("pull_requests", []) if p["repo"].casefold() not in excluded_repositories()]
    repos = sorted({i["repo"] for i in issues} | set(owned), key=str.casefold)
    view = params.get("view", [""])[0]
    if view not in ("repos", "activity", "releases", "incoming", "submitted", "pulls"):
        view = ""
    issue_views = ("incoming", "submitted")

    filtered = [
        i for i in issues
        if (
            state == "all"
            or i["state"] == state
            or (state == "unread" and unread_comments(i, reads))
        )
        and (view != "incoming" or i.get("incoming", False))
        and (view != "submitted" or not i.get("incoming", False))
        and (not repo or i["repo"] == repo)
        and query.lower() in (
            i["title"] + " " + i["repo"] + " " +
            str(i["number"]) + " " + " ".join(i["labels"])
        ).lower()
    ]

    page = [
        '<!doctype html><html lang="en"><head>',
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        ('<meta http-equiv="refresh" content="3">' if active else ''),
        '<link rel="icon" type="image/svg+xml" href="/icon.svg?v=3">',
        '<title>GitGenie</title><style>', CSS,
        '</style></head><body><main>',
        '<header><div class="brand"><img src="/icon.svg?v=3" alt=""><div><h1>Git<span>Genie</span></h1>',
        f'<small>@{escape(USER)}</small></div></div>',
        '<div class="syncbar"><div>',
        f'<strong>{escape(sync_state) if active else "Sync warning" if cache.get("error") else "Last sync"}</strong>',
        '<small>' + escape(cache.get("last_sync", "First scan pending").replace("T", " ").replace("+00:00", " UTC")) + '</small></div>',
        '<form method="post" action="/sync">',
        f'<input type="hidden" name="csrf" value="{CSRF_TOKEN}">',
        '<button class="sync-button" type="submit">↻ Sync now</button></form></div></header>',
        ('<div class="account-actions"><a href="/settings">Settings</a>'
         '<form action="/logout" method="post">'
         f'<input type="hidden" name="csrf" value="{CSRF_TOKEN}">'
         '<button type="submit">Sign out</button></form></div>' if SETTINGS is not None else ''),
        '<div class="desk"><nav aria-label="Dashboard">'
    ]
    current = view or state
    title = "Issues"
    for key, name, count in [
        ("unread", "Unread replies", unread_count),
        ("open", "Open issues", len(opened)),
        ("closed", "Closed issues", len(closed)),
        ("all", "All issues", len(issues)),
        ("submitted", "My submitted issues", sum(not i.get("incoming", False) for i in opened)),
        ("incoming", "Incoming issues", sum(i.get("incoming", False) for i in opened)),
        ("pulls", "Pull requests", sum(p["state"] == "open" for p in pulls)),
        ("repos", "Repositories", len(repos)),
        ("activity", "Issue updates", unread_events),
        ("releases", "Releases", unread_releases)
    ]:
        param = "view" if key in ("repos", "activity", "releases", "incoming", "submitted", "pulls") else "state"
        selected = ' aria-current="page"' if key == current else ""
        if selected:
            title = name
        highlight = ' class="badge"' if count and key in ("unread", "activity", "releases") else ""
        page.append(f'<a href="/?{param}={key}"{selected}>{name}<b{highlight}>{count}</b></a>')
    page.append(f'</nav><section class="inbox"><h2>{title}</h2>')

    if view == "repos":
        page.append(
            '<section id="repositories" class="activity-panel">'
            + ('' if repos else '<p>No repositories discovered yet.</p>')
        )

        for name in sorted(repos, key=lambda r: (r not in owned, r.casefold())):
            own_label = "My repository" + (" · Archived" if owned[name]["archived"] else "") if name in owned else "Issue repository"
            if name.casefold() in excluded_repositories():
                own_label += " · Maintainer and release monitoring paused"
            pr_count = sum(p["repo"] == name and p["state"] == "open" for p in pulls)
            opened_count = sum(
                i["repo"] == name and i["state"] == "open"
                for i in issues
            )

            closed_count = sum(
                i["repo"] == name and i["state"] == "closed"
                for i in issues
            )

            url = "/?" + urllib.parse.urlencode({
                "state": "all",
                "repo": name
            }) + "#issues"

            page.append(
                f'<a class="repository-row" href="{escape(url)}">'
                f'<strong>{escape(name)}</strong>'
                f'<span class="meta">{escape(own_label)} · {opened_count} open issues · '
                f'{closed_count} closed · {pr_count} open PRs · View issues →</span>'
                '</a>'
            )

        page.append('</section>')

    notice = params.get("sync", [""])[0]

    if notice == "cooldown" and cooldown > 0:
        page.append(
            '<div class="warning">Manual synchronization is '
            f'available again in approximately {cooldown} seconds.</div>'
        )

    if notice == "busy" and active:
        page.append(
            '<div class="warning">Synchronization is already '
            'in progress.</div>'
        )

    if view == "pulls":
        if not pulls:
            page.append('<article>No pull requests found in your public repositories.</article>')
        for pr in sorted(pulls, key=lambda p: (p["state"] != "open", -int(p["id"]))):
            url = pr["url"] if pr["url"].startswith("https://github.com/") else "#"
            status = "Merged" if pr.get("merged") else pr["state"].capitalize()
            page.append('<article>'
                        f'<span class="{escape(pr["state"])}">● {escape(status)}</span>'
                        f'<div class="issue"><a href="{escape(url)}" target="_blank" rel="noopener noreferrer">'
                        f'#{pr["number"]} · {escape(pr["title"])} ↗</a></div>'
                        f'<div class="meta">{escape(pr["repo"])} · @{escape(pr["author"])} · '
                        f'Updated {escape(pr["updated"][:10])}</div></article>')
    if view == "activity":
        page.append(target_panel(render_issue_events(unread_events, issue_events), "issue-activity", True))
    if view == "releases":
        page.append(target_panel(render_release_panel(
            unread_releases, watched, release_events, cache), "repository-releases", True))

    if cache.get("error"):
        page.append(
            '<div class="warning">Sync warning: ' +
            escape(cache["error"]) +
            '. Previously cached issues are retained.</div>'
        )

    if view and view not in issue_views:
        return finish(page)
    preserve_view = f'<input type="hidden" name="view" value="{view}">' if view in issue_views else ''
    page.append(
        f'<form id="issues">{preserve_view}<input name="q" aria-label="Search issues" placeholder="Search titles, labels or numbers" '
        f'value="{escape(query)}"><select name="state" aria-label="Issue status">'
    )

    for key, name in [
        ("open", "Open issues"),
        ("closed", "Closed issues"),
        ("all", "All issues"),
        ("unread", "Unread replies")
    ]:
        selected = " selected" if state == key else ""
        page.append(f'<option value="{key}"{selected}>{name}</option>')

    page.append('</select><select name="repo" aria-label="Repository">')
    page.append('<option value="">All repositories</option>')

    for name in repos:
        selected = " selected" if repo == name else ""
        page.append(
            f'<option value="{escape(name)}"{selected}>'
            f'{escape(name)}</option>'
        )

    page.append('</select><button>Filter</button></form>')
    page.append(f'<small>{len(filtered)} matching issues</small>')

    for name in sorted({i["repo"] for i in filtered}):
        group = [i for i in filtered if i["repo"] == name]
        page.append(f'<h3>{escape(name)} <small>{len(group)}</small></h3>')

        for issue in sorted(group, key=lambda i: i["updated"], reverse=True):
            status = issue["state"]
            url = issue["url"]

            if not url.startswith("https://github.com/"):
                url = "#"

            page.append(
                '<article>'
                f'<span class="{status}">● {status.capitalize()}</span>'
                f'<div class="issue"><a href="{escape(url)}" '
                'target="_blank" rel="noopener noreferrer">'
                f'#{issue["number"]} · {escape(issue["title"])} ↗'
                '</a></div>'
                f'<div class="meta">{("Incoming · @" + escape(issue.get("author", "ghost")) + " · ") if issue.get("incoming") else ""}Created: {issue["created"][:10]}'
                f' · Updated: {issue["updated"][:10]}'
                f' · {issue["comments"]} comments</div>'
            )

            page.append(render_discussion(issue, reads))

            for label in issue["labels"]:
                page.append(f'<span class="label">{escape(label)}</span>')

            page.append('</article>')

    if not filtered:
        if query or repo:
            page.append(f'<article>No matching issues. <a href="/?state={escape(state)}">Clear filters</a></article>')
        elif active:
            page.append('<article>Checking GitHub…</article>')
        elif view == "incoming" and cache.get("last_sync"):
            page.append('<article>No matching incoming issues in your public repositories.</article>')
        elif state == "unread" and cache.get("last_sync"):
            page.append('<article>You’re caught up. No unread replies.</article>')
        else:
            page.append('<article>No issues in this view.</article>')


    return finish(page)


def finish(page):
    frequency = (f"{INTERVAL // 3600} h" if INTERVAL % 3600 == 0 else
                 f"{INTERVAL // 60} min" if INTERVAL % 60 == 0 else f"{INTERVAL} s")
    page.append('</section></div>')
    page.append(
        f'<footer>GitGenie v0.4.1 · Read-only GitHub access · '
        f'Automatic sync every {frequency}'
        '</footer></main></body></html>'
    )

    return "".join(page).encode("utf-8")

FORM_CSS = """
body{min-height:100vh;background:radial-gradient(ellipse at top left,#aa56b822,transparent 65%),var(--bg)}
main.form-page{max-width:560px;padding:clamp(16px,6vh,64px) 20px}
.form-page header{border-radius:20px 20px 0 0;justify-content:flex-start}
.form-card{background:var(--card);padding:clamp(20px,5vw,32px);border:1px solid var(--border);border-radius:0 0 20px 20px}
.form-card form{display:block;margin:0}
.form-card label{display:block;font-weight:600;margin:18px 0 6px}
.form-card input:not([type=hidden]),.form-card select{width:100%;min-width:0;display:block}
.form-card small{display:block;line-height:1.45;margin-top:6px}
.form-card h2{margin-top:26px}
.form-card button{margin-top:20px;width:100%;background:var(--accent);color:var(--bg);font-weight:650}
.form-card a{color:var(--accent);font-weight:600}
.form-card p{line-height:1.55}
.form-card .warning:empty{display:none}
"""


def form_page(title, content):
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{escape(title)} · GitGenie</title><link rel="icon" href="/icon.svg">'
            '<style>' + CSS + FORM_CSS + '</style></head><body><main class="form-page">'
            '<header><div class="brand"><img src="/icon.svg" alt=""><div><h1>Git<span>Genie</span></h1>'
            '</div></div></header><section class="form-card">' + content + '</section></main></body></html>').encode()


class Handler(BaseHTTPRequestHandler):
    def forwarded_request(self):
        # Proxies must preserve Host and set X-Forwarded-Proto.
        return any(self.headers.get(name) for name in
                   ("X-Forwarded-Proto", "Forwarded", "X-Forwarded-For", "X-Forwarded-Host"))

    def lan_host(self):
        host = self.headers.get("Host", "")
        match = re.fullmatch(r"(?:([0-9.]+)|\[([0-9a-fA-F:]+)\])(?::[0-9]+)?", host)
        if not match:
            return False
        try:
            ip = ipaddress.ip_address(match.group(1) or match.group(2))
        except ValueError:
            return False
        return any(ip in network for network in LAN_NETWORKS)

    def lan_peer(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
        except ValueError:
            return False
        return ip.is_loopback or any(ip in network for network in LAN_NETWORKS)

    def cookie_mode(self):
        if self.forwarded_request():
            return "secure"
        host = self.headers.get("Host", "").lower()
        if re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", host) and self.lan_peer():
            return "loopback"
        if ALLOW_LAN_HTTP and self.lan_host() and self.lan_peer():
            return "lan"
        return "secure"

    def allow_request(self):
        if not self.forwarded_request() and self.lan_host() and self.cookie_mode() != "lan":
            self.send_error(403, "LAN HTTP is disabled. Use HTTPS or enable LAN HTTP explicitly.")
            return False
        return True

    def cookie_name(self, name):
        mode = self.cookie_mode()
        return name if mode == "secure" else name.removeprefix("__Host-") + "-" + mode

    def lan_warning(self):
        return f'<p class="warning" role="note">{LAN_WARNING}</p>' if self.cookie_mode() == "lan" else ""

    def has_session(self):
        return valid_session(self.cookie(SESSION_COOKIE), self.cookie_name(SESSION_COOKIE))

    def cookie(self, name):
        return cookie_value(self.headers.get("Cookie", ""), self.cookie_name(name))

    def set_cookie(self, name, token, age):
        return cookie_header(self.cookie_name(name), token, age, secure=self.cookie_mode() == "secure")

    def redirect(self, location, cookies=()):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        for value in cookies:
            self.send_header("Set-Cookie", value)
        self.end_headers()

    def authorized(self):
        if SETTINGS is not None:
            if self.has_session():
                return True
            if self.command == "GET":
                self.redirect("/login")
            else:
                self.send_error(401, "Sign in first")
            return False
        if AUTH == "off" or self.legacy_login():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="GitGenie", charset="UTF-8"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def login_page(self, message="", status=200):
        nonce = secrets.token_urlsafe(32)
        content = (self.lan_warning() + f'<h2>Sign in</h2><div class="warning" role="alert">{escape(message)}</div>'
                   '<form method="post" action="/login">'
                   f'<input type="hidden" name="nonce" value="{nonce}">'
                   '<label for="username">Username</label><input id="username" name="username" value="admin" autocomplete="username" required maxlength="40">'
                   '<label for="password">Password</label><input id="password" name="password" type="password" autocomplete="current-password" required maxlength="128">'
                   '<button type="submit">Sign in</button></form>')
        headers = [("Set-Cookie", self.set_cookie(LOGIN_COOKIE, nonce, 600))]
        if status == 429:
            headers.append(("Retry-After", "60"))
        self.respond(form_page("Sign in", content), "text/html; charset=utf-8", status, headers)

    def login(self, fields):
        nonce = self.cookie(LOGIN_COOKIE)
        submitted = fields.get("nonce", [""])[0]
        if not nonce or not secrets.compare_digest(nonce.encode(), submitted.encode()):
            self.login_page("Sign-in form expired. Use HTTPS, localhost, or explicitly enabled LAN HTTP and try again.", 403)
            return
        with SESSION_LOCK:
            result = verify_login(fields.get("username", [""])[0], fields.get("password", [""])[0])
            if result == "ok":
                token = start_session(self.cookie_name(SESSION_COOKIE))
                self.redirect("/", [self.set_cookie(SESSION_COOKIE, token, SESSION_TTL),
                                    self.set_cookie(LOGIN_COOKIE, "", 0)])
            else:
                self.login_page("Too many attempts. Try again in one minute." if result == "limited" else
                                "Incorrect username or password.", 429 if result == "limited" else 401)

    def settings_page(self, message="", status=200):
        settings = SETTINGS
        options = "".join(f'<option value="{seconds}"' + (' selected' if settings["interval"] == seconds else '') +
                          f'>{label}</option>' for seconds, label in [(1800,"Every 30 minutes"),(3600,"Every hour"),(14400,"Every 4 hours"),(43200,"Every 12 hours"),(86400,"Daily")])
        content = (self.lan_warning() + f'<a href="/">← Dashboard</a><h2>Settings</h2><div class="warning" role="status">{escape(message)}</div>'
                   f'<p>GitHub account: <strong>@{escape(settings["user"])}</strong></p>'
                   '<form method="post" action="/settings">'
                   f'<input type="hidden" name="csrf" value="{CSRF_TOKEN}">'
                   '<label for="interval">Synchronization interval</label><select name="interval" id="interval">' + options + '</select>'
                   f'<label for="repos">Additional release repositories</label><input id="repos" name="repos" value="{escape(settings.get("repos", ""))}" maxlength="750" spellcheck="false" autocomplete="off">'
                   '<small>Comma-separated owner/repository names. Previously tracked releases stay monitored unless excluded.</small>'
                   f'<label for="excluded">Excluded repositories</label><input id="excluded" name="excluded" value="{escape(settings.get("excluded", ""))}" maxlength="750" spellcheck="false" autocomplete="off">'
                   '<small>Comma-separated owner/repository names. Pauses incoming issue, pull request and release monitoring; your submitted issues remain tracked.</small>'
                   '<h2>Credentials</h2><label for="token">New GitHub token (optional)</label><input type="password" id="token" name="token" maxlength="255" autocomplete="off" data-lpignore="true">'
                   '<small>Leave blank to keep the existing token.</small>'
                   '<label for="new-password">New dashboard password (optional)</label><input type="password" id="new-password" name="password" minlength="12" maxlength="128" autocomplete="new-password">'
                   '<label for="confirm">Confirm new password</label><input type="password" id="confirm" name="confirm" maxlength="128" autocomplete="new-password">'
                   '<label for="current-password">Current dashboard password</label><input type="password" id="current-password" name="current_password" maxlength="128" required autocomplete="current-password">'
                   '<button type="submit">Save settings</button></form>')
        self.respond(form_page("Settings", content), "text/html; charset=utf-8", status)

    def change_settings(self, fields):
        global SETTINGS, INTERVAL, CSRF_TOKEN
        with SESSION_LOCK:
            if not self.has_session():
                self.send_error(401, "Sign in first")
                return
            result = verify_login("admin", fields.get("current_password", [""])[0])
            if result != "ok":
                self.settings_page("Too many attempts. Try again in one minute." if result == "limited" else
                                   "Current password is incorrect.", 429 if result == "limited" else 403)
                return
            try:
                updated = setup.update_settings(SETTINGS, fields)
                setup.replace_settings(updated)
            except setup.SetupError as exc:
                self.settings_page(str(exc), 400)
                return
            except OSError:
                self.settings_page("Could not save settings. Check the configuration volume.", 500)
                return
            password_changed = updated["verifier"] != SETTINGS["verifier"]
            SETTINGS = updated
            INTERVAL = updated["interval"]
            os.environ["EXTRA_RELEASE_REPOS"] = updated["repos"]
            SYNC_WAKE.set()
            if password_changed:
                SESSIONS.clear()
                CSRF_TOKEN = secrets.token_urlsafe(32)
                self.redirect("/login", [self.set_cookie(SESSION_COOKIE, "", 0)])
                return
            self.redirect("/settings?saved=1")

    def legacy_login(self):
        password = Path(PASSWORD_FILE).read_bytes().strip()
        expected = b"Basic " + base64.b64encode(b"admin:" + password)
        if len(password) >= 12 and secrets.compare_digest(
            self.headers.get("Authorization", "").encode(), expected
        ):
            return True
        return False

    def setup_page(self, message=""):
        html = (setup.ROOT / "setup.html").read_text().replace("{{CSS}}", CSS)
        html = html.replace("{{LAN_WARNING}}", self.lan_warning()).replace("{{CSRF}}", CSRF_TOKEN).replace("{{ERROR}}", escape(message))
        self.respond(html.encode(), "text/html; charset=utf-8")

    def finish_setup(self, fields):
        global PENDING, CSRF_TOKEN
        with SETUP_LOCK:
            if not PENDING:
                self.send_error(409)
                return
            try:
                settings = setup.prepare(fields)
                setup.persist(settings)
            except setup.SetupError as exc:
                self.setup_page(str(exc))
                return
            except OSError:
                self.setup_page("Could not save settings. Check the configuration volume.")
                return
            activate(settings)
            PENDING = False
            CSRF_TOKEN = secrets.token_urlsafe(32)
            threading.Thread(target=worker, daemon=True).start()
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path not in ("/health", "/icon.svg", "/favicon.ico") and not self.allow_request():
            return

        if url.path == "/icon.svg":
            self.respond(APP_ICON, "image/svg+xml")
        elif url.path == "/favicon.ico":
            self.send_response(302)
            self.send_header("Location", "/icon.svg")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif url.path == "/health":
            self.respond(b"OK", "text/plain")
        elif url.path == "/setup.js":
            self.respond((setup.ROOT / "setup.js").read_bytes(), "application/javascript")
        elif PENDING and url.path in ("/", "/setup"):
            self.setup_page()
        elif PENDING:
            self.send_error(404)
        elif url.path == "/login" and SETTINGS is not None:
            if self.has_session():
                self.redirect("/")
            else:
                self.login_page()
        elif not self.authorized():
            return
        elif url.path == "/settings" and SETTINGS is not None:
            self.settings_page("Settings saved." if urllib.parse.parse_qs(url.query).get("saved") == ["1"] else "")
        elif url.path == "/":
            self.respond(
                render(urllib.parse.parse_qs(url.query)),
                "text/html; charset=utf-8"
            )
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.allow_request():
            return
        if self.path == "/setup":
            if not PENDING:
                self.send_error(409)
                return
        elif PENDING:
            self.send_error(403)
            return
        elif self.path == "/login" and SETTINGS is not None:
            pass
        elif not self.authorized():
            return
        if self.path not in (
            "/setup", "/login", "/settings", "/logout",
            "/sync", "/read", "/event-read", "/release-read"
        ):
            self.send_error(404)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))

            if not 0 < length <= 8192:
                raise ValueError()

            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError()

            fields = urllib.parse.parse_qs(
                self.rfile.read(length).decode("utf-8"),
                max_num_fields=12
            )

        except (ValueError, UnicodeError):
            self.send_error(400)
            return

        if self.path == "/login" and SETTINGS is not None:
            self.login(fields)
            return
        supplied = fields.get("csrf", [""])[0]

        if not secrets.compare_digest(
            supplied.encode("utf-8"),
            CSRF_TOKEN.encode("utf-8")
        ):
            self.send_error(403)
            return

        if self.path == "/setup":
            self.finish_setup(fields)
            return

        if self.path == "/settings" and SETTINGS is not None:
            self.change_settings(fields)
            return
        if self.path == "/logout" and SETTINGS is not None:
            with SESSION_LOCK:
                SESSIONS.pop(session_key(self.cookie(SESSION_COOKIE), self.cookie_name(SESSION_COOKIE)), None)
            self.redirect("/login", [self.set_cookie(SESSION_COOKIE, "", 0)])
            return
        if self.path in ("/login", "/settings", "/logout"):
            self.send_error(404)
            return
        if self.path == "/release-read":
            try:
                release_id = int(fields["release"][0])

                if release_id <= 0:
                    raise ValueError()

            except (KeyError, ValueError, IndexError):
                self.send_error(400)
                return

            mark_release_read(release_id)

            self.send_response(303)
            self.send_header("Location", "/?view=releases")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if self.path == "/event-read":
            try:
                event_id = int(fields["event"][0])

                if event_id <= 0:
                    raise ValueError()

            except (KeyError, ValueError, IndexError):
                self.send_error(400)
                return

            mark_event_read(event_id)

            self.send_response(303)
            self.send_header("Location", "/?view=activity")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if self.path == "/read":
            try:
                issue_id = int(fields["issue"][0])
                ids = [
                    int(value)
                    for value in fields["ids"][0].split(",")
                ]

                if not 1 <= len(ids) <= 100:
                    raise ValueError()

            except (KeyError, ValueError, IndexError):
                self.send_error(400)
                return

            mark_comments_read(issue_id, ids)

            self.send_response(303)
            self.send_header("Location", "/?state=unread")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        result = request_sync()

        self.send_response(303)
        self.send_header("Location", "/?sync=" + result)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def respond(self, body, content_type, status=200, headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; connect-src 'self'; img-src 'self'; style-src 'unsafe-inline'; "
            "form-action 'self'; base-uri 'none'"
        )
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def activate(settings):
    global USER, INTERVAL, SETTINGS
    user = settings["user"] if settings is not None else USER
    with connect() as db:
        previous = db.execute("SELECT value FROM cache WHERE key='account'").fetchone()
        if previous and json.loads(previous[0]) != user.casefold():
            raise RuntimeError("Use a separate data directory for a different GitHub account")
        db.execute("INSERT OR IGNORE INTO cache VALUES ('account', ?)", (json.dumps(user.casefold()),))
    if settings is not None:
        USER = user
        INTERVAL = settings["interval"]
        os.environ["EXTRA_RELEASE_REPOS"] = settings["repos"]
        SETTINGS = settings


def bootstrap():
    global PENDING
    Path(DB).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    initialize()
    PENDING = False
    if setup.CONFIG.exists():
        activate(json.loads(setup.CONFIG.read_text()))
    elif USER:
        validate_config()
        activate(None)
    elif load() or os.getenv("LEGACY_USER"):
        raise RuntimeError("Existing data found. Restore your configuration or use compose.legacy.yaml.")
    else:
        PENDING = True
        print(f"GitGenie setup code: {setup.CODE}", flush=True)


def main():
    bootstrap()
    with ThreadingHTTPServer((BIND, PORT), Handler) as server:
        if not PENDING:
            threading.Thread(target=worker, daemon=True).start()
        print(f"GitGenie listening on port {PORT}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()

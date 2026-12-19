import os
import json
import sqlite3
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
    with open(TOKEN_FILE, encoding="utf-8") as file:
        token = file.read().strip()

    if not token:
        raise RuntimeError("GitHub token file is empty")

    return token


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def connect():
    return sqlite3.connect(DB, timeout=15)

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
                "User-Agent": "GenieDesk/0.1.0-dev",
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


def save_comment_snapshot(issues):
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
            role = "Issue author"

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



def watched_repositories(issues):
    repos = {i["repo"] for i in issues}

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

    return sorted(repos, key=str.casefold)


def fetch_releases(repo):
    path = urllib.parse.quote(repo, safe="/")

    request = urllib.request.Request(
        f"https://api.github.com/repos/{path}/releases"
        "?per_page=30",
        headers={
            "Authorization": "Bearer " + github_token(),
            "User-Agent": "GenieDesk/0.1.0-dev",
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


def sync_releases(issues):
    repos = watched_repositories(issues)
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
    with connect() as db:
        watched = [
            (repo, checked, json.loads(latest))
            for repo, checked, latest in db.execute("""
                SELECT repo, checked, latest
                FROM release_watch
                ORDER BY repo COLLATE NOCASE
            """)
        ]

        unread = db.execute("""
            SELECT COUNT(*) FROM release_items
            WHERE seen=0
        """).fetchone()[0]

        events = [
            json.loads(row[0])
            for row in db.execute("""
                SELECT payload FROM release_items
                WHERE seen=0
                ORDER BY id DESC
                LIMIT 30
            """)
        ]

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


def synchronize():
    issues = []
    for page in range(1, 11):
        query = urllib.parse.urlencode({
            "q": f"is:issue is:public author:{USER}",
            "sort": "updated",
            "order": "desc",
            "per_page": 100,
            "page": page
        })

        request = urllib.request.Request(
            "https://api.github.com/search/issues?" + query,
            headers={
                "User-Agent": "GenieDesk/0.1.0-dev",
                "Authorization": "Bearer " + github_token(),
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"
            }
        )

        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.load(response)
            print(
                "GitHub search API: limit=" +
                str(response.headers.get("X-RateLimit-Limit")) +
                ", remaining=" +
                str(response.headers.get("X-RateLimit-Remaining")),
                flush=True
            )

        if result["incomplete_results"] or result["total_count"] > 1000:
            raise RuntimeError("Incomplete GitHub search; cached data retained")

        for item in result["items"]:
            issues.append({
                "id": item["id"],
                "number": item["number"],
                "title": item["title"],
                "repo": item["repository_url"].split("/repos/")[-1],
                "state": item["state"],
                "url": item["html_url"],
                "created": item["created_at"],
                "updated": item["updated_at"],
                "comments": item["comments"],
                "labels": [x["name"] for x in item["labels"]]
            })

        if len(result["items"]) < 100:
            break

    unique = {i["id"]: i for i in issues}
    issues = list(unique.values())

    if len(issues) != result["total_count"]:
        raise RuntimeError("GitHub results changed during search; retry pending")

    print("Checking issue discussions...", flush=True)

    for issue in issues:
        issue["discussion"] = fetch_comments(issue)

    save_comment_snapshot(issues)
    sync_releases(issues)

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
.stats{display:grid;grid-template-columns:
repeat(auto-fit,minmax(140px,1fr));gap:12px;margin:22px 0}
@media(max-width:600px){
.stats{grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}
.stat-link:last-child{grid-column:1/-1}
.syncbar{flex-wrap:wrap}
.issue,.meta,.repository-row{overflow-wrap:anywhere}
input,select{max-width:100%;min-width:0}
}
.stat,article{background:var(--card);
border:1px solid var(--border);border-radius:12px;padding:18px}
.stat strong{display:block;font-size:30px;margin-top:5px}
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

.stat-link{
display:block;
position:relative;
cursor:pointer;
transition:transform .15s,border-color .15s,box-shadow .15s
}
.stat-link:hover{
text-decoration:none;
border-color:var(--accent);
transform:translateY(-3px);
box-shadow:0 5px 15px rgba(0,0,0,.10)
}
.stat-link:focus-visible{
outline:2px solid var(--accent);
outline-offset:3px
}
.tile-arrow{
position:absolute;
right:14px;
bottom:14px;
color:var(--muted);
font-size:18px
}
.stat-link:hover .tile-arrow{
color:var(--accent)
}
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

    issues = cache.get("issues", [])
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
    repos = sorted({i["repo"] for i in issues})

    filtered = [
        i for i in issues
        if (
            state == "all"
            or i["state"] == state
            or (state == "unread" and unread_comments(i, reads))
        )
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
        '<link rel="icon" type="image/svg+xml" href="/icon.svg?v=2">',
        '<title>GenieDesk</title><style>', CSS,
        '</style></head><body><main>',
        '<header><div class="brand"><img src="/icon.svg?v=2" alt=""><div><h1>Genie<span>Desk</span></h1>',
        f'<small>Personal GitHub tracker · @{escape(USER)}</small>',
        '</div></div><div class="muted">',
        'Last sync: ' + escape(cache.get("last_sync", "Pending")),
        '</div></header>',
        '<div class="syncbar">',
        f'<form method="post" action="/sync">'
        f'<input type="hidden" name="csrf" value="{CSRF_TOKEN}">'
        '<button class="sync-button" type="submit">↻ Sync Now</button>'
        '</form>',
        f'<span class="muted">Status: {escape(sync_state)}</span>',
        '</div>',
        '<div class="stats">'
    ]

    tile_links = {
        "Open issues": "/?state=open#issues",
        "Closed issues": "/?state=closed#issues",
        "Repositories": "/?state=all&view=repos#repositories",
        "Total issues": "/?state=all#issues",
        "Unread replies": "/?state=unread#issues",
        "Issue updates": "/?view=activity#issue-activity",
        "New releases": "/?view=releases#repository-releases"
    }

    for name, value in [
        ("Open issues", len(opened)),
        ("Closed issues", len(closed)),
        ("Repositories", len(repos)),
        ("Total issues", len(issues)),
        ("Unread replies", unread_count),
        ("Issue updates", unread_events),
        ("New releases", unread_releases)
    ]:
        page.append(
            f'<a class="stat stat-link" '
            f'href="{escape(tile_links[name])}" '
            f'aria-label="View {escape(name.lower())}">'
            f'<small>{name}</small>'
            f'<strong>{value}</strong>'
            '<span class="tile-arrow" aria-hidden="true">→</span>'
            '</a>'
        )

    page.append('</div>')

    view = params.get("view", [""])[0]

    if view == "repos":
        page.append(
            '<section id="repositories" class="activity-panel">'
            '<h2>Repositories</h2>'
        )

        for name in repos:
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
                f'<span class="meta">{opened_count} open · '
                f'{closed_count} closed · View issues →</span>'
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

    page.append(
        target_panel(
            render_issue_events(unread_events, issue_events),
            "issue-activity",
            view == "activity"
        )
    )

    page.append(
        target_panel(
            render_release_panel(
                unread_releases, watched, release_events, cache
            ),
            "repository-releases",
            view == "releases"
        )
    )

    if cache.get("error"):
        page.append(
            '<div class="warning">Sync warning: ' +
            escape(cache["error"]) +
            '. Previously cached issues are retained.</div>'
        )

    page.append(
        f'<form id="issues"><input name="q" placeholder="Search issues..." '
        f'value="{escape(query)}"><select name="state">'
    )

    for key, name in [
        ("open", "Open issues"),
        ("closed", "Closed issues"),
        ("all", "All issues"),
        ("unread", "Unread replies")
    ]:
        selected = " selected" if state == key else ""
        page.append(f'<option value="{key}"{selected}>{name}</option>')

    page.append('</select><select name="repo">')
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
        page.append(f'<h2>{escape(name)} · {len(group)}</h2>')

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
                f'<div class="meta">Created: {issue["created"][:10]}'
                f' · Updated: {issue["updated"][:10]}'
                f' · {issue["comments"]} comments</div>'
            )

            page.append(render_discussion(issue, reads))

            for label in issue["labels"]:
                page.append(f'<span class="label">{escape(label)}</span>')

            page.append('</article>')

    if not filtered:
        page.append('<article>No matching issues yet.</article>')

    page.append(
        f'<footer>GenieDesk v0.1.0-dev · Read-only GitHub access · '
        f'Automatic sync every {INTERVAL} seconds'
        '</footer></main></body></html>'
    )

    return "".join(page).encode("utf-8")

class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        if AUTH == "off":
            return True
        password = Path(PASSWORD_FILE).read_bytes().strip()
        expected = b"Basic " + base64.b64encode(b"admin:" + password)
        if len(password) >= 12 and secrets.compare_digest(
            self.headers.get("Authorization", "").encode(), expected
        ):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="GenieDesk", charset="UTF-8"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)

        if url.path == "/icon.svg":
            self.respond(APP_ICON, "image/svg+xml")
        elif url.path == "/health":
            self.respond(b"OK", "text/plain")
        elif not self.authorized():
            return
        elif url.path == "/":
            self.respond(
                render(urllib.parse.parse_qs(url.query)),
                "text/html; charset=utf-8"
            )
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.authorized():
            return
        if self.path not in (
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
                max_num_fields=8
            )

        except (ValueError, UnicodeError):
            self.send_error(400)
            return

        supplied = fields.get("csrf", [""])[0]

        if not secrets.compare_digest(
            supplied.encode("utf-8"),
            CSRF_TOKEN.encode("utf-8")
        ):
            self.send_error(403)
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
            self.send_header("Location", "/")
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
            self.send_header("Location", "/")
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

    def respond(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
            "form-action 'self'; base-uri 'none'"
        )
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    validate_config()
    Path(DB).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    initialize()
    with connect() as db:
        previous = db.execute("SELECT value FROM cache WHERE key='account'").fetchone()
        if previous and json.loads(previous[0]) != USER.casefold():
            raise RuntimeError("Use a separate data directory for a different GitHub account")
        db.execute("INSERT OR IGNORE INTO cache VALUES ('account', ?)", (json.dumps(USER.casefold()),))
    with ThreadingHTTPServer((BIND, PORT), Handler) as server:
        threading.Thread(target=worker, daemon=True).start()
        print(f"GenieDesk listening on port {PORT}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()

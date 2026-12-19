<img src="icon.svg" alt="GitGenie jeweled bottle" width="96">

# GitGenie

A self-hosted inbox for your public GitHub issues and repositories. Find unread replies, see which issues closed or reopened, and follow releases across repositories. Reading an update here changes only your local dashboard.

## Maintainer dashboard

Your public, personally owned repositories now appear automatically, even when they have no issues. Incoming reports from other users and your submitted issues have separate views; pull requests in your repositories have their own list. Release monitoring includes owned repositories. Existing databases and read receipts are retained, and historical incoming discussion replies are baselined on first upgrade. New incoming reports appear in the open issue count; comments are tracked for unread replies, not PR reviews. Private repositories and organization-owned repositories are not automatically discovered. Use Settings to pause incoming issue, pull request and release monitoring for individual repositories. Your own submitted issues remain tracked. PR review notifications are not yet implemented.

## First installation

On a machine with Git and Docker Compose v2, download the source and build it:

```sh
git clone https://github.com/njmike73/GitGenie.git
cd GitGenie
docker compose up -d --build
docker compose logs gitgenie
```

1. Open http://127.0.0.1:8789 on the Docker host. Enter the latest setup code from the logs, your GitHub username and a [fine-grained token](https://github.com/settings/personal-access-tokens/new) with public read-only access. Keep the token and setup code private.
2. Choose a sync interval and add any extra release repositories as a comma-separated list of owner/repository names. The default interval is four hours.
3. Create a separate dashboard password of at least 12 characters. After verification, sign in as **admin** with that password.

The first successful scan marks historical replies and releases as read. Check the last sync and warnings in the header. The health endpoint only confirms the web service responds.

For a remote Docker host, run `ssh -N -L 8789:127.0.0.1:8789 user@host` on your computer, replacing user and host with your SSH login. Open the same local URL. Keep the default loopback binding. Use a trusted HTTPS reverse proxy outside the host, or the loopback SSH tunnel above. For HTTPS, configure the reverse proxy to preserve the original Host and forward X-Forwarded-Proto. Direct HTTP on a LAN address is unsupported. Anyone with the latest code and access to an unconfigured instance can set it up. A restart before setup generates a new code.

## Sign-in and settings

Sign in as `admin` with the existing dashboard password. Session cookies are host-only, HttpOnly and SameSite=Strict, and Secure for HTTPS/non-loopback hosts. Direct localhost or loopback SSH-tunnel access uses separate local-only cookie names for HTTP compatibility; sessions expire after 12 hours or a container restart. Five failed sign-in attempts within one minute temporarily throttle further attempts. Sign out to end your session. Settings requires your current password to make changes. Change the sync interval, additional release repositories, repository exclusions, GitHub token or password. The old token is never displayed. Changing the dashboard password invalidates every session. GitHub account changes require a fresh database.

## Upgrading from GenieDesk

GitGenie was previously named GenieDesk. The database filename is deliberately unchanged for compatibility. Keep both database and configuration volumes when upgrading. An existing browser-configured Compose project must keep its original project name or explicitly map its existing volumes. Stop the old service before starting the renamed service on the same port.

## Existing installations using configure.py

Keep your existing project folder, .env, secrets/ directory and named database volume. Use the legacy Compose file for every command, including upgrades.

```sh
docker compose -f compose.legacy.yaml up -d --build
```

This reuses GITHUB_USER, EXTRA_RELEASE_REPOS, SYNC_INTERVAL, DESK_AUTH and the mounted secret files. New browser installs use a different configuration volume. The standard Compose file refuses setup when it detects existing account data or a legacy username. Keep the same GitHub account for each database. Legacy secret-file installations retain their existing HTTP Basic authentication and file-based settings; use a localhost SSH tunnel or HTTPS for them.

## Storage and recovery

The desk_data volume contains geniedesk.db. The desk_config volume contains settings.json including the GitHub token in plaintext and a salted dashboard password verifier. Protect this volume and encrypt backups. Keep configuration out of source control. Stop the service before backing up or restoring both volumes together. Running docker compose down retains volumes. Adding -v deletes them.

If the token expires, sign in to Settings and supply a replacement read-only token. Browser-configured users can change passwords in Settings. The wizard only runs at first installation. If you forget the dashboard password, restore your configuration from backup; a password reset flow is not included.

## Limits and tests

Each search handles up to 1,000 matching public issues or pull requests. Repository discovery is capped at 10,000 public owned repositories. Incomplete searches retain the previous cache. Each scan checks up to 30 recent releases per repository, including prereleases. State changes between scans can be missed. Reply suggestions use the latest human comment. Previously discovered repositories remain tracked.

Run `python3 -m unittest discover -s tests -v` with Python 3.11+ for offline tests. CI also checks Docker Compose and exercises the wizard and inbox in Chromium using simulated GitHub access. Previous releases were live-tested on ReCasaOS with native HTTPS. CI uses a clean browser setup and simulated GitHub access; it is not a comprehensive security audit.

MIT License © 2026 Michael Cavallo

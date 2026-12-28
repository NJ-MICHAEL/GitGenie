<img src="icon.svg" alt="GitGenie jeweled bottle" width="96">

# GitGenie

Current stable release: [v1.4.1](https://github.com/NJ-MICHAEL/GitGenie/releases/tag/v1.4.1).

A self-hosted inbox for your public GitHub issues and repositories. Find unread replies, see which issues closed or reopened, and follow releases across repositories. Reading an update here changes only your local dashboard.

## Maintainer dashboard

Your public, personally owned repositories now appear automatically, even when they have no issues. Incoming reports from other users and your submitted issues have separate views; pull requests in your repositories have their own list. Release monitoring includes owned repositories. Existing databases and read receipts are retained, and historical incoming discussion replies are baselined on first upgrade. New incoming reports appear in the open issue count; comments are tracked for unread replies, not PR reviews. Private repositories and organization-owned repositories are not automatically discovered. Use Settings to pause incoming issue, pull request and release monitoring for individual repositories. Your own submitted issues remain tracked. PR review notifications are not yet implemented.

## First installation

On a machine with Git and Docker Compose v2, download the source and build it:

```sh
git clone https://github.com/NJ-MICHAEL/GitGenie.git
cd GitGenie
docker compose up -d --build
docker compose logs gitgenie
```

1. Open http://127.0.0.1:8789 on the Docker host. Enter the latest setup code from the logs, your GitHub username and a [fine-grained token](https://github.com/settings/personal-access-tokens/new) with public read-only access. Keep the token and setup code private.
2. Choose a sync interval and add any extra release repositories as a comma-separated list of owner/repository names. The default interval is four hours.
3. Create a separate dashboard password of at least 12 characters. After verification, sign in as **admin** with that password.

The first successful scan marks historical replies and releases as read. Check the last sync and warnings in the header. The health endpoint only confirms the web service responds.

For a remote Docker host, run `ssh -N -L 8789:127.0.0.1:8789 user@host` on your computer, replacing user and host with your SSH login. Open the same local URL. Keep the default loopback binding. Use a trusted HTTPS reverse proxy outside the host, or the loopback SSH tunnel above. For HTTPS, configure the reverse proxy to preserve the original Host and forward X-Forwarded-Proto. Anyone with the latest code and access to an unconfigured instance can set it up. A restart before setup generates a new code.

## Optional LAN HTTP access

The default is localhost only. To use plain HTTP from another device on a trusted local network, create a `.env` file alongside `compose.yaml`:

```dotenv
HOST_IP=192.168.1.50
GITGENIE_ALLOW_LAN_HTTP=true
```

Replace the example IP with your server's private LAN address. Recreate the container with `docker compose up -d --build`, then open `http://192.168.1.50:8789` using your actual IP. In CasaOS, set the published port's host IP to your LAN address and set the container environment variable `GITGENIE_ALLOW_LAN_HTTP=true`. Use a private IP literal rather than a DNS name for HTTP. HTTPS reverse proxies continue to use Secure cookies.

**Warning:** HTTP sends credentials, setup tokens and session traffic without encryption. Only enable it on a trusted private network. Restrict the published port with your firewall, never forward it from the Internet, and disable LAN HTTP when using an HTTPS reverse proxy instead. IP checks are not a substitute for a firewall. To disable LAN HTTP, remove the setting or set it to `false` and restore the localhost port binding.

## Sign-in and settings

Sign in as `admin` with the existing dashboard password. Session cookies are host-only, HttpOnly and SameSite=Strict, and Secure for HTTPS. Localhost and optional LAN HTTP use separate cookies and session scopes; sessions expire after 12 hours or a container restart. Five failed sign-in attempts within one minute temporarily throttle further attempts. Sign out to end your session. Settings requires your current password to make changes. Change the sync interval, additional release repositories, repository exclusions, GitHub token or password. The old token is never displayed. Changing the dashboard password invalidates every session. GitHub account changes require a fresh database.

## Storage and recovery

The `desk_data` volume contains the SQLite database. The desk_config volume contains settings.json including the GitHub token in plaintext and a salted dashboard password verifier. Protect this volume and encrypt backups. Keep configuration out of source control. Stop the service before backing up or restoring both volumes together. Running docker compose down retains volumes. Adding -v deletes them.

If the token expires, sign in to Settings and supply a replacement read-only token. Browser-configured users can change passwords in Settings. The wizard only runs at first installation. If you forget the dashboard password, restore your configuration from backup; a password reset flow is not included.

## Limits and tests

Each search handles up to 1,000 matching public issues or pull requests. Repository discovery is capped at 10,000 public owned repositories. Incomplete searches retain the previous cache. Each scan checks up to 30 recent releases per repository, including prereleases. State changes between scans can be missed. Reply suggestions use the latest human comment. Previously discovered repositories remain tracked.

Run `python3 -m unittest discover -s tests -v` with Python 3.11+ for offline tests. CI also checks Docker Compose and exercises the wizard and inbox in Chromium using simulated GitHub access. Previous releases were live-tested on ReCasaOS with native HTTPS. CI uses a clean browser setup and simulated GitHub access; it is not a comprehensive security audit.

MIT License © 2026 Michael Cavallo

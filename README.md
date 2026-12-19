<img src="icon.svg" alt="GenieDesk jeweled bottle" width="96">

# GenieDesk

GenieDesk helps one person follow their public GitHub issues across repositories. See unread replies, closures, reopenings, and new releases in one dashboard. Marking an item read only changes the local SQLite database.

## Run the development build

Use Python 3.11+ for setup and Docker Compose v2 for the app. Create a fine-grained GitHub token with read-only access to public repositories. Keep the token private.

```sh
python3 configure.py
docker compose up -d --build
```

Open http://127.0.0.1:8789 on the Docker host. Sign in as **admin** with the dashboard password you chose. The first successful scan treats existing comments and releases as read. Use **Sync Now** for an early check. A healthy container only confirms that the web server responds. Check the last sync and any warnings in the dashboard.

## Settings

Edit the generated `.env` and run `docker compose up -d --force-recreate`.

| Variable | Behavior |
| --- | --- |
| GITHUB_USER | Required GitHub username. Use a fresh data volume for a different account. |
| EXTRA_RELEASE_REPOS | Optional comma-separated owner/repository names. Previously discovered repositories remain tracked. |
| SYNC_INTERVAL | Seconds between scans. Defaults to 14400 with a minimum of 300. |
| HOST_PORT | Defaults to 8789. |
| HOST_IP | Defaults to 127.0.0.1. Keep the service local. |
| DESK_AUTH | Defaults to on. Only use off in an isolated trusted environment. |

The dashboard uses HTTP Basic authentication. Keep it on loopback and use an SSH tunnel for remote administration. Avoid exposing the port to the internet. For a remote Docker host, run `ssh -N -L 8789:127.0.0.1:8789 user@host` on your computer and open the same local URL.

Keep the secrets directory private (mode 0700). Compose mounts each file read-only for the unprivileged container user. Store backup credentials separately. To rotate either credential, replace the corresponding file in secrets/ with a readable file inside that private directory and recreate the container. Never commit secrets, .env or database files.

## Data and limits

The named volume desk_data contains /data/geniedesk.db. Stop the service before copying its data. Use `docker compose down` to stop and retain the volume. Adding `-v` deletes the volume.

Search handles up to 1,000 authored public issues. Incomplete searches retain the last issue cache. Each scan checks up to 30 recent releases per repository including prereleases. State changes between polls can be missed. The reply suggestion is based on the latest human comment.

Run `python3 -m unittest discover -s tests -v` for offline tests. Docker Compose is the initial packaging target. CasaOS and ReCasaOS integration still needs testing.

MIT License © 2026 Michael Cavallo

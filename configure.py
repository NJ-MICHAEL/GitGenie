"""Create local Compose settings once, without overwriting an existing install."""
import getpass
import os
from pathlib import Path
import re
import warnings


def main():
    os.chdir(Path(__file__).resolve().parent)
    os.umask(0o077)
    warnings.simplefilter("error", getpass.GetPassWarning)
    if os.path.lexists(".env") or os.path.lexists("secrets"):
        raise SystemExit("Existing settings found. Review .env and secrets/ manually.")
    user = input("GitHub username: ").strip()
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?", user):
        raise SystemExit("Invalid GitHub username")
    token = getpass.getpass("Public read-only GitHub token: ").strip()
    password = getpass.getpass("New dashboard password (12+ characters): ").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_]+", token) or len(password) < 12 or password == token:
        raise SystemExit("Check the token and choose a separate password of at least 12 characters.")
    if getpass.getpass("Repeat dashboard password: ").strip() != password:
        raise SystemExit("Passwords do not match")
    Path("secrets").mkdir(mode=0o700)
    for name, value in (("github_token", token), ("desk_password", password)):
        path = Path("secrets") / name
        with path.open("x", encoding="utf-8") as file:
            file.write(value + "\n")
        # Compose bind mounts individual files for UID 10001. Parent stays private.
        path.chmod(0o444)
    with open(".env", "x", encoding="utf-8") as file:
        file.write(f"GITHUB_USER={user}\nEXTRA_RELEASE_REPOS=\nSYNC_INTERVAL=14400\n")
    print("Configured. Run docker compose -f compose.legacy.yaml up -d --build and sign in as admin.")


if __name__ == "__main__":
    main()

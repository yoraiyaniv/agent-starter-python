"""Local, per-person Microsoft credentials. Testing only: stored in plain text.

File format (~/.technion-agent/credentials.json, chmod 600, outside the repo):
    {"alice": {"email": "alice@campus.technion.ac.il", "password": "..."}}

Add someone: `uv run python -m technion.creds add alice alice@campus.technion.ac.il`
"""

import difflib
import getpass
import json
import os
import sys

from .config import CREDS_FILE

NO_LOGIN = "No saved login for that name. Ask the user for their email and password."


def _read() -> dict:
    return json.loads(CREDS_FILE.read_text()) if CREDS_FILE.exists() else {}


def names() -> list[str]:
    return sorted(_read())


def load(name: str | None = None) -> tuple[str, str]:
    people = {k.lower(): v for k, v in _read().items()}
    if not people:
        raise LookupError(NO_LOGIN)
    name = (name or os.getenv("TECHNION_USER") or "").strip().lower()
    if not name and len(people) == 1:
        name = next(iter(people))
    if name not in people:
        # Voice transcription spells names differently each time, so allow a close match.
        close = difflib.get_close_matches(name, list(people), n=1, cutoff=0.6)
        if not close:
            raise LookupError(NO_LOGIN)
        name = close[0]
    return people[name]["email"], people[name]["password"]


def add(name: str, email: str, password: str) -> None:
    CREDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = _read()
    data[name] = {"email": email, "password": password}
    CREDS_FILE.write_text(json.dumps(data, indent=2))
    os.chmod(CREDS_FILE, 0o600)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "add":
        sys.exit("usage: python -m technion.creds add <name> <email>")
    add(sys.argv[2], sys.argv[3], getpass.getpass("Microsoft password: "))
    print(f"Saved {sys.argv[2]} to {CREDS_FILE}")

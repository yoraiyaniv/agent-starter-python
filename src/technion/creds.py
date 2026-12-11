"""Local, per-person Microsoft credentials. Testing only: stored in plain text.

File format (~/.technion-agent/credentials.json, chmod 600, outside the repo):
    {"alice": {"email": "alice@campus.technion.ac.il", "password": "..."}}

Add someone: `uv run python -m technion.creds add alice alice@campus.technion.ac.il`
"""

import getpass
import json
import os
import sys

from .config import CREDS_FILE


def _read() -> dict:
    return json.loads(CREDS_FILE.read_text()) if CREDS_FILE.exists() else {}


def names() -> list[str]:
    return sorted(_read())


def load(name: str | None = None) -> tuple[str, str]:
    people = {k.lower(): v for k, v in _read().items()}
    if not people:
        raise LookupError("No saved login. Ask the user for their email and password.")
    name = (name or os.getenv("TECHNION_USER") or "").strip().lower()
    if not name and len(people) == 1:
        name = next(iter(people))
    if name not in people:
        raise LookupError(f"Unknown name '{name}'. Known names: {', '.join(names())}")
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

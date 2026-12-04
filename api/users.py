"""User accounts for the web UI, stored in users.json in the storage folder
(STORAGE_DIR when set, e.g. Render's persistent disk; otherwise next to settings.json).

Passwords are never stored: each user has a PBKDF2-SHA256 hash with its own salt.
Manage accounts with `python manage_users.py` (add / list / remove / reset).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
from pathlib import Path

from config import load_config

# Override for tests; normally resolved from the storage folder at call time so
# accounts live on the persistent disk and survive redeploys.
USERS_FILE: Path | None = None
_ITERATIONS = 310_000
_lock = threading.Lock()


def users_file(path: Path | None = None) -> Path:
    return path or USERS_FILE or (load_config().paths.storage_dir / "users.json")


def _hash(password: str, salt: bytes, iterations: int = _ITERATIONS) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations).hex()


# The shared team sign-in "Voucher". Only a salted PBKDF2 hash is kept here, never
# the password itself (this file goes to GitHub). To change the password without
# a code change, set APP_DEFAULT_PASSWORD (Render env var / .env); to switch the
# shared account off, set APP_DEFAULT_PASSWORD=off and use manage_users.py.
DEFAULT_USERNAME = "voucher"
_DEFAULT_ACCOUNT = {
    "display_name": "Voucher",
    "salt": "268e082a45d79f5dbe79c8f0e680ae56",
    "iterations": 310_000,
    "password_hash": "1c802f95e4c68453d1ddd63dda4244b2044aaf0ba552cfddfa9212a0dec7ece7",
}


def _default_users() -> dict[str, dict]:
    override = os.getenv("APP_DEFAULT_PASSWORD", "").strip()
    if override.lower() == "off":
        return {}
    if not override:
        return {DEFAULT_USERNAME: dict(_DEFAULT_ACCOUNT)}
    salt = bytes.fromhex(_DEFAULT_ACCOUNT["salt"])
    return {DEFAULT_USERNAME: {**_DEFAULT_ACCOUNT, "password_hash": _hash(override, salt)}}


def _env_users() -> dict[str, dict]:
    """Accounts from the APP_USERS_JSON environment variable (hashed, never plain).

    For hosts with no persistent disk and no shell (Render free plan): make the
    accounts locally, run `python manage_users.py export`, and paste the output
    into APP_USERS_JSON. They come back on every restart.
    """
    raw = os.getenv("APP_USERS_JSON", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return {u.lower(): rec for u, rec in data.get("users", {}).items()}


def _load_file(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8") or "{}")
    return {u.lower(): rec for u, rec in data.get("users", {}).items()}


def _load(path: Path) -> dict[str, dict]:
    users = _default_users()
    users.update(_env_users())
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        users.update({u.lower(): rec for u, rec in data.get("users", {}).items()})
    return users


def export_json(path: Path | None = None) -> str:
    """All accounts (hashes only) as one line, for the APP_USERS_JSON env var."""
    return json.dumps({"users": _load(users_file(path))}, separators=(",", ":"))


def _save(path: Path, users: dict[str, dict]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"users": users}, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def set_user(username: str, password: str, display_name: str = "", path: Path | None = None) -> None:
    """Create a user or reset their password."""
    username = username.strip().lower()
    if not username or not password:
        raise ValueError("Username and password are required.")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    path = users_file(path)
    salt = secrets.token_bytes(16)
    with _lock:
        users = _load_file(path)  # write only file accounts, never the built-in/env ones
        users[username] = {
            "display_name": display_name or users.get(username, {}).get("display_name") or username,
            "salt": salt.hex(),
            "iterations": _ITERATIONS,
            "password_hash": _hash(password, salt),
        }
        _save(path, users)


def remove_user(username: str, path: Path | None = None) -> bool:
    path = users_file(path)
    with _lock:
        users = _load_file(path)  # write only file accounts, never the built-in/env ones
        removed = users.pop(username.strip().lower(), None) is not None
        if removed:
            _save(path, users)
        return removed


def list_users(path: Path | None = None) -> list[tuple[str, str]]:
    return sorted((u, rec.get("display_name", u)) for u, rec in _load(users_file(path)).items())


def authenticate(username: str, password: str, path: Path | None = None) -> str | None:
    """Return the user's display name if the password is right, else None."""
    rec = _load(users_file(path)).get((username or "").strip().lower())
    if rec is None:
        # Spend the same time as a real check so usernames can't be probed by timing.
        _hash(password or "", b"\x00" * 16)
        return None
    expected = rec["password_hash"]
    actual = _hash(password or "", bytes.fromhex(rec["salt"]), int(rec.get("iterations", _ITERATIONS)))
    return rec.get("display_name", username) if hmac.compare_digest(actual, expected) else None

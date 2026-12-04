"""JWT sign-in for the web UI. Accounts live in users.json (see api/users.py)."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from config import load_config

_bearer_scheme = HTTPBearer(auto_error=False)
# Generated key lives in the storage folder (persistent disk on Render). Tests override.
_SECRET_FILE: Path | None = None
_PLACEHOLDER_SECRETS = {"", "local-dev-change-me"}
TOKEN_HOURS = 12


def signing_key() -> str:
    """APP_SECRET_KEY from .env, or a random key generated once and kept on disk.

    Never the placeholder: a known key would let anyone forge a sign-in token.
    """
    configured = load_config().auth.secret_key
    if configured not in _PLACEHOLDER_SECRETS:
        return configured
    path: Path = _SECRET_FILE or (load_config().paths.storage_dir / ".app_secret")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def create_access_token(username: str, display_name: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": username,
        "name": display_name,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=TOKEN_HOURS)).timestamp()),
    }
    return jwt.encode(payload, signing_key(), algorithm="HS256")


def decode_token(token: str) -> dict[str, str]:
    try:
        payload = jwt.decode(token, signing_key(), algorithms=["HS256"])
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired. Please sign in again.") from exc
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Please sign in.") from exc
    if not payload.get("sub"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Please sign in.")
    return {"username": str(payload["sub"]), "name": str(payload.get("name") or payload["sub"])}


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> dict[str, str]:
    """FastAPI dependency: the signed-in user, or 401."""
    if credentials is None or not credentials.credentials:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Please sign in.")
    return decode_token(credentials.credentials)

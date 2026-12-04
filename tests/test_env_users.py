"""Accounts from APP_USERS_JSON: how users sign in on a host with no disk and no shell."""

from __future__ import annotations

from pathlib import Path

import api.users as users


def test_exported_accounts_work_from_env_var_alone(tmp_path: Path, monkeypatch) -> None:
    local = tmp_path / "local_users.json"
    users.set_user("asha", "asha-pass-1", "Asha Verma", path=local)
    exported = users.export_json(path=local)
    assert "asha-pass-1" not in exported  # hashes only

    # Fresh server: no users file at all, only the env var.
    monkeypatch.setenv("APP_USERS_JSON", exported)
    empty = tmp_path / "nothing_here.json"
    assert users.authenticate("asha", "asha-pass-1", path=empty) == "Asha Verma"
    assert users.authenticate("asha", "wrong-password", path=empty) is None


def test_broken_env_var_is_ignored_not_fatal(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APP_USERS_JSON", "{not json")
    assert users.authenticate("asha", "x" * 10, path=tmp_path / "u.json") is None

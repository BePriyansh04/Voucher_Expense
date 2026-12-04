"""On Render everything that must survive a redeploy lives under STORAGE_DIR (/data)."""

from __future__ import annotations

from pathlib import Path

import api.auth as auth
import api.users as users
from config import BASE_DIR, load_config


def test_accounts_key_db_reports_live_on_the_storage_disk(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("APP_SECRET_KEY", "")
    monkeypatch.setattr(users, "USERS_FILE", None)
    monkeypatch.setattr(auth, "_SECRET_FILE", None)

    users.set_user("asha", "asha-pass-1", "Asha")
    assert (tmp_path / "users.json").exists()
    assert users.authenticate("asha", "asha-pass-1") == "Asha"

    key = auth.signing_key()
    assert (tmp_path / ".app_secret").read_text().strip() == key
    assert auth.signing_key() == key  # stable across calls (and restarts)

    paths = load_config().paths
    for p in (paths.database_path, paths.output_dir, paths.logs_dir, paths.supporting_documents_dir):
        assert tmp_path in p.parents or p == tmp_path, p
    # The policy workbook ships with the code, not the disk.
    assert BASE_DIR in paths.master_rules_path.parents


def test_configured_secret_wins_over_generated_one(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("APP_SECRET_KEY", "render-generated-value-1234567890")
    monkeypatch.setattr(auth, "_SECRET_FILE", None)
    assert auth.signing_key() == "render-generated-value-1234567890"
    assert not (tmp_path / ".app_secret").exists()

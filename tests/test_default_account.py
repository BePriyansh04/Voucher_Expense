"""The shared team sign-in works out of the box; its password is never in the code."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import api.users as users

# The real shared password is never written in the repo. Set it locally to run
# the sign-in check:  $env:SHARED_PASSWORD_FOR_TEST = "..." ; python -m pytest
SHARED_PASSWORD = os.getenv("SHARED_PASSWORD_FOR_TEST", "")
needs_password = pytest.mark.skipif(not SHARED_PASSWORD, reason="SHARED_PASSWORD_FOR_TEST not set")


@needs_password
def test_shared_account_signs_in_case_insensitively(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("APP_DEFAULT_PASSWORD", raising=False)
    path = tmp_path / "none.json"
    assert users.authenticate("Voucher", SHARED_PASSWORD, path=path) == "Voucher"
    assert users.authenticate("voucher", SHARED_PASSWORD, path=path) == "Voucher"
    assert users.authenticate("Voucher", SHARED_PASSWORD.swapcase(), path=path) is None  # case-sensitive


@needs_password
def test_password_is_not_in_source() -> None:
    src = Path(users.__file__).read_text(encoding="utf-8")
    assert SHARED_PASSWORD not in src


def test_password_can_be_changed_or_switched_off_by_env(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "none.json"
    monkeypatch.setenv("APP_DEFAULT_PASSWORD", "A-new-team-pass-9")
    assert users.authenticate("Voucher", "not-the-new-one-1", path=path) is None
    assert users.authenticate("Voucher", "A-new-team-pass-9", path=path) == "Voucher"

    monkeypatch.setenv("APP_DEFAULT_PASSWORD", "off")
    assert users.authenticate("Voucher", "A-new-team-pass-9", path=path) is None


def test_adding_other_users_does_not_copy_shared_account_to_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("APP_DEFAULT_PASSWORD", raising=False)
    path = tmp_path / "users.json"
    users.set_user("asha", "asha-pass-1", "Asha", path=path)
    assert "voucher" not in path.read_text()
    assert dict(users.list_users(path=path)).keys() == {"asha", "voucher"}

"""The list of employees behind iERP's "Name" filter, cached for the UI dropdown.

Reading the list needs a logged-in browser session against iERP, which is slow
and must not run while a verification is using the same ERP login. So the list
is cached in `employees.json` and refreshed two ways:

  * free, on every verification run - `select_employee` already reads the whole
    dropdown to pick one person, so it hands the options here at no extra cost;
  * explicitly, through the run queue, for the very first use (empty cache).

Entries keep iERP's own text ("ABHISHEK VERMA - 2833") plus the code pulled out
of it, because several staff share a name and only the code tells them apart.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import AppConfig

logger = logging.getLogger(__name__)

CACHE_NAME = "employees.json"
_lock = threading.Lock()

# iERP's placeholder rows, which are not people.
_PLACEHOLDERS = {"all", "select", ""}


def cache_path(cfg: AppConfig) -> Path:
    return cfg.paths.storage_dir / CACHE_NAME


def _code_of(text: str) -> str:
    m = re.search(r"-\s*(\d+)\s*$", text or "")
    return m.group(1) if m else ""


def to_entries(options: list[tuple[str, str]] | list[list[str]]) -> list[dict[str, str]]:
    """Turn raw <option> (value, text) pairs into employee entries, dropping
    placeholders and duplicates while keeping iERP's own ordering."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for value, text in ((o[0], o[1]) for o in options):
        label = " ".join((text or "").split())
        if label.strip().lower().strip("<> ") in _PLACEHOLDERS:
            continue
        key = f"{value}|{label}"
        if key in seen:
            continue
        seen.add(key)
        code = _code_of(label)
        out.append(
            {
                "value": value,
                "label": label,
                "code": code,
                # What a run should be filtered by: the code is unambiguous, so
                # prefer it; fall back to the full option text.
                "filter": code or label,
                "name": re.sub(r"\s*-\s*\d+\s*$", "", label).strip() or label,
            }
        )
    return out


def load(cfg: AppConfig) -> dict[str, Any]:
    path = cache_path(cfg)
    if not path.exists():
        return {"employees": [], "fetched_at": "", "count": 0}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError) as exc:
        logger.warning("Could not read the employee list cache (%s); treating it as empty.", exc)
        return {"employees": [], "fetched_at": "", "count": 0}
    employees = data.get("employees") or []
    return {"employees": employees, "fetched_at": data.get("fetched_at", ""), "count": len(employees)}


def save(cfg: AppConfig, options: list[tuple[str, str]] | list[list[str]]) -> dict[str, Any]:
    """Replace the cache with these options. A short list is ignored: iERP shows
    only the signed-in user before the page is ready, and overwriting thousands
    of names with one would empty the dropdown."""
    entries = to_entries(options)
    if not entries:
        return load(cfg)
    with _lock:
        current = load(cfg)
        if len(entries) < 2 and current["count"] > len(entries):
            logger.info("Ignoring a %d-entry employee list; keeping the cached %d.", len(entries), current["count"])
            return current
        payload = {"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "employees": entries}
        path = cache_path(cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    logger.info("Employee list cached: %d entries.", len(entries))
    return {"employees": entries, "fetched_at": payload["fetched_at"], "count": len(entries)}


def refresh_from_erp(cfg: AppConfig, progress: Any = None) -> dict[str, Any]:
    """Log in to iERP, open the Cash Payment list and read its Name dropdown.

    Drives a browser, so callers must run it through the run queue - two ERP
    sessions at once would fight over the same login.
    """
    from erp.erp_client import erp_browser_session
    from erp.fetch_vouchers import navigate_to_cash_pay_vouchers, read_employee_options
    from erp.login import login_to_erp

    emit = progress or (lambda _m: None)
    emit("Opening browser session to read the employee list...")
    with erp_browser_session(cfg) as (_ctx, page):
        emit(f"Logging in to Desire iERP as {cfg.erp.username or '(no username set)'}...")
        login_to_erp(page, cfg)
        emit("Opening the Cash Payment list...")
        navigate_to_cash_pay_vouchers(page, cfg)
        options = read_employee_options(page)
    result = save(cfg, options)
    emit(f"Employee list updated: {result['count']} employees.")
    return result

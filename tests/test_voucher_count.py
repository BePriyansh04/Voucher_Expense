"""The run log must say how many vouchers iERP has for the range, not the Max vouchers cap."""

from __future__ import annotations

from types import SimpleNamespace

import erp.fetch_vouchers as fv


def _summaries(n: int):
    return [SimpleNamespace(voucher_id=f"v{i}", voucher_no=f"GPV/{i}") for i in range(n)]


def test_cap_reports_grid_count_and_cap(monkeypatch) -> None:
    monkeypatch.setattr(fv, "filter_vouchers", lambda *a, **k: _summaries(34))
    monkeypatch.setattr(fv, "find_first_visible_locator", lambda *a, **k: None)  # single page
    log: list[str] = []
    picked, _ = fv.fetch_vouchers_bulk(None, None, max_vouchers=2, progress=log.append, fetch_details=False)
    assert len(picked) == 2
    assert log == ["Found 34 voucher(s) in the iERP grid for this date range; checking the first 2 (Max vouchers)."]


def test_more_pages_beyond_cap_are_flagged_with_plus(monkeypatch) -> None:
    monkeypatch.setattr(fv, "filter_vouchers", lambda *a, **k: _summaries(50))
    monkeypatch.setattr(fv, "find_first_visible_locator", lambda *a, **k: object())  # a page 2 exists
    log: list[str] = []
    fv.fetch_vouchers_bulk(None, None, max_vouchers=5, progress=log.append, fetch_details=False)
    assert log[0].startswith("Found 50+ voucher(s)")


def test_no_cap_reports_plain_count(monkeypatch) -> None:
    monkeypatch.setattr(fv, "filter_vouchers", lambda *a, **k: _summaries(34))
    monkeypatch.setattr(fv, "find_first_visible_locator", lambda *a, **k: None)
    log: list[str] = []
    picked, _ = fv.fetch_vouchers_bulk(None, None, progress=log.append, fetch_details=False)
    assert len(picked) == 34
    assert log == ["Found 34 voucher(s) in the iERP grid."]

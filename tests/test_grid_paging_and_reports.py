"""Grid paging survives a slow postback; the downloaded report holds only the run's vouchers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import openpyxl

import erp.fetch_vouchers as fv


# ---------------------------------------------------------------- paging


class _SlowPager:
    """3 grid pages of 50. After a pager click, the next 2 reads still return the
    OLD page (postback not started yet) - the race that stopped runs at 50."""

    def __init__(self) -> None:
        self.page_no = 1
        self.pending: int | None = None
        self.stale_reads = 0
        self.url = "https://ierp.invalid/DesireIERP/General/CashPayVouchers.aspx"

    def read(self) -> str:
        if self.pending is not None:
            if self.stale_reads < 2:
                self.stale_reads += 1
            else:
                self.page_no, self.pending, self.stale_reads = self.pending, None, 0
        return f"page{self.page_no}"

    def wait_for_timeout(self, _ms) -> None:
        pass


def _rows(page_no: int):
    return [SimpleNamespace(voucher_id=f"p{page_no}-{i}", voucher_no=f"GPV/{page_no}{i:02d}") for i in range(50)]


def test_paging_waits_for_postback_and_collects_every_page(monkeypatch) -> None:
    pager = _SlowPager()
    monkeypatch.setattr(fv, "filter_vouchers", lambda *a, **k: _rows(1))
    monkeypatch.setattr(fv, "read_stable_content", lambda page: page.read())
    monkeypatch.setattr(fv, "parse_voucher_list_html", lambda html, base_url="": _rows(int(html[4:])))

    def next_link(page, selectors, timeout_ms=0):
        if page.page_no >= 3 or page.pending is not None:
            return None
        return SimpleNamespace(click=lambda **kw: setattr(page, "pending", page.page_no + 1))

    monkeypatch.setattr(fv, "find_first_visible_locator", next_link)
    cfg = SimpleNamespace(erp=SimpleNamespace(navigation_timeout_ms=5000))
    summaries, _ = fv.fetch_vouchers_bulk(pager, cfg, fetch_details=False)
    assert len(summaries) == 150
    assert summaries[-1].voucher_id == "p3-49"


# --------------------------------------------------------------- reports


def test_download_report_holds_only_this_runs_vouchers_and_keeps_reviews(tmp_path: Path, monkeypatch) -> None:
    import main
    from config import load_config
    from database.database import VoucherDatabase
    from modules.master_rules import create_master_rules_workbook, load_expense_rules
    from tests.test_voucher_validator import _sample_line

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    cfg = load_config()
    create_master_rules_workbook(tmp_path / "rules.xlsx")
    rules = load_expense_rules(tmp_path / "rules.xlsx")
    db = VoucherDatabase(cfg.paths.database_path)
    stats = {k: 0 for k in ("new_items", "updated_items", "approve_count", "disapprove_count",
                            "suspect_count", "technical_error_count", "documents_ai_read")}
    checker = main.VoucherChecker(cfg, db, rules, "r1", False, stats, emit=lambda _m: None)
    for vid in ("old-1", "old-2", "new-1"):
        line = _sample_line(voucher_id=vid, voucher_no=f"GPV/{vid}")
        line.source_hash = vid
        checker.submit(vid, [line], [], "")
    checker.finish()

    def rows(path: Path) -> list[tuple]:
        ws = openpyxl.load_workbook(path)["Voucher_Verification"]
        return list(ws.iter_rows(min_row=2, values_only=True))

    log: list[str] = []
    main._write_reports(cfg, {"old-1", "old-2"}, log.append)
    out = cfg.paths.output_dir
    run_file, all_file = out / main.RUN_REPORT_NAME, out / main.ALL_REPORT_NAME
    assert len(rows(run_file)) == 2 and len(rows(all_file)) == 3

    # Accounts reviews old-1 in the run report.
    wb = openpyxl.load_workbook(run_file)
    ws = wb["Voucher_Verification"]
    hdr = [c.value for c in ws[1]]
    r = next(i for i in range(2, ws.max_row + 1) if ws.cell(i, hdr.index("Voucher ID") + 1).value == "GPV/old-1")
    ws.cell(r, hdr.index("Reviewer Decision") + 1).value = "APPROVED"
    wb.save(run_file)

    # Next run covers only new-1: download shows 1 voucher; the review is not lost.
    main._write_reports(cfg, {"new-1"}, log.append)
    assert [x[0] for x in rows(run_file)] == ["GPV/new-1"]
    all_rows = rows(all_file)
    dec_col = hdr.index("Reviewer Decision")
    assert {x[0]: x[dec_col] for x in all_rows}["GPV/old-1"] == "APPROVED"
    assert "1 line item(s) from this run" in log[-1] and "All 3 Cash Payment line item(s)" in log[-1]

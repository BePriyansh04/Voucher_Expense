"""Live-run pipeline: checking overlaps with iERP downloads, keeps order, isolates failures.

The browser, iERP pages and the per-voucher check are all faked; only the
scheduling in main.run_verification is real.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import main
from erp.erp_client import ERPError

DOWNLOAD_S = 0.4
CHECK_S = 0.4


@pytest.fixture()
def fake_erp(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    state = SimpleNamespace(
        vouchers=[SimpleNamespace(voucher_no=f"GPV/{i}", voucher_id=f"v{i}") for i in range(1, 6)],
        downloaded=[],
        opened=[],
        download_done_at=[],
        check_started_at=[],
        checked=[],
        check_threads=set(),
        fail_check_on=None,
        halt_download_on=None,
    )

    @contextmanager
    def session(_cfg):
        yield None, None

    def fetch(page, cfg, **kw):
        assert kw.get("fetch_details") is False  # one visit per voucher, done by the main loop
        return state.vouchers, []

    def open_detail(page, cfg, summary, inspect_dom=False):
        state.opened.append(summary.voucher_id)
        return summary, ""

    def download(page, cfg, voucher):
        time.sleep(DOWNLOAD_S)
        state.downloaded.append(voucher.voucher_id)
        state.download_done_at.append(time.perf_counter())
        return []

    def normalize(voucher):
        # A download failure is isolated per voucher by run_verification itself, so
        # the run-halting ERPError is raised from the browser loop here instead.
        if voucher.voucher_id == state.halt_download_on:
            raise ERPError("Session expired while opening CashPayVoucher.aspx.")
        return [SimpleNamespace(voucher_id=voucher.voucher_id, voucher_no=voucher.voucher_no)]

    def check(**kw):
        vid = kw["lines"][0].voucher_id
        state.check_threads.add(threading.current_thread().name)
        if vid == state.fail_check_on:
            raise RuntimeError("boom")
        state.check_started_at.append(time.perf_counter())
        time.sleep(CHECK_S)
        state.checked.append(vid)
        kw["stats"]["approve_count"] += 1

    monkeypatch.setattr(main, "erp_browser_session", session)
    monkeypatch.setattr(main, "login_to_erp", lambda *a, **k: None)
    monkeypatch.setattr(main, "fetch_vouchers_bulk", fetch)
    monkeypatch.setattr(main, "fetch_voucher_detail_isolated", open_detail)
    monkeypatch.setattr(main, "_line_decisions", lambda cfg, db, rules, lines, h, f: [(l, True, "new") for l in lines])
    monkeypatch.setattr(main, "build_voucher_context", lambda lines, rules: "")
    monkeypatch.setattr(main, "download_voucher_attachments", download)
    monkeypatch.setattr(main, "normalize_voucher_record", normalize)
    monkeypatch.setattr(main, "_process_normalized_voucher", check)
    return state


def test_checks_overlap_downloads_and_keep_order(fake_erp) -> None:
    log: list[str] = []
    t0 = time.perf_counter()
    res = main.run_verification("20-Nov-2026", "27-Nov-2026", progress=log.append)
    elapsed = time.perf_counter() - t0

    n = len(fake_erp.vouchers)
    assert res["ok"] is True
    assert fake_erp.checked == [f"v{i}" for i in range(1, n + 1)]
    assert res["stats"]["approve_count"] == n
    assert all(name.startswith("voucher-check") for name in fake_erp.check_threads)
    # Overlap, measured directly rather than by wall-clock (which varies with load):
    # checking voucher 1 must start before the browser finishes the last download.
    assert fake_erp.check_started_at[0] < fake_erp.download_done_at[-1]
    assert elapsed < n * (DOWNLOAD_S + CHECK_S) * 2, elapsed  # sanity only
    assert any("queued for checking" in m for m in log)


def test_real_checker_writes_sqlite_from_worker_thread(tmp_path: Path, monkeypatch) -> None:
    """No fakes inside the check: real validation + SQLite writes on the checker thread."""
    from config import load_config
    from database.database import VoucherDatabase
    from modules.master_rules import create_master_rules_workbook, load_expense_rules
    from tests.test_voucher_validator import _sample_line

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    cfg = load_config()
    create_master_rules_workbook(tmp_path / "rules.xlsx")
    rules = load_expense_rules(tmp_path / "rules.xlsx")
    db = VoucherDatabase(tmp_path / "pipe.db")
    stats = {k: 0 for k in ("new_items", "updated_items", "approve_count", "disapprove_count",
                            "suspect_count", "technical_error_count", "documents_ai_read")}

    checker = main.VoucherChecker(cfg, db, rules, "run1", False, stats, emit=lambda _m: None)
    line = _sample_line()
    line.source_hash = "h"
    checker.submit("[1/1] GPV/100", [line], [], "")
    checker.finish()

    assert stats["technical_error_count"] == 0
    assert stats["new_items"] == 1
    # No supportings on a line that requires them -> evidenced breach.
    assert stats["disapprove_count"] == 1
    needed, reason = db.needs_processing("vid-100", 1, "h", [], main.engine_version(rules, cfg))
    assert (needed, reason) == (False, "unchanged")


def test_each_voucher_page_opened_once_right_before_its_download(fake_erp) -> None:
    main.run_verification("20-Nov-2026", "27-Nov-2026", progress=lambda _m: None)
    assert fake_erp.opened == fake_erp.downloaded == [f"v{i}" for i in range(1, 6)]


def test_gemini_reads_overlap_across_vouchers_but_decisions_stay_in_order(tmp_path: Path, monkeypatch) -> None:
    """4 vouchers x 1 file: the fake Gemini call only returns once all 4 are in flight
    together, which is impossible if vouchers are read one after another."""
    from PIL import Image

    from config import load_config
    from database.database import VoucherDatabase
    from erp.fetch_attachments import DownloadedAttachment
    from modules.gemini_client import ExtractedDocumentSchema, GeminiAnalysisResult
    from modules.master_rules import create_master_rules_workbook, load_expense_rules
    from tests.test_voucher_validator import _sample_line

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("ENABLE_GEMINI_API", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MAX_CONCURRENCY", "8")
    cfg = load_config()
    create_master_rules_workbook(tmp_path / "rules.xlsx")
    rules = load_expense_rules(tmp_path / "rules.xlsx")
    db = VoucherDatabase(tmp_path / "par.db")

    barrier = threading.Barrier(4, timeout=5)

    class FakeClient:
        def __init__(self, _cfg):
            pass

        def analyze_document(self, doc, voucher_context=""):
            barrier.wait()
            return GeminiAnalysisResult(
                status="SUCCESS",
                model="gemini-3.8-flash",
                data=ExtractedDocumentSchema(document_type="Non-GST Bill", readability="Clear", extraction_confidence=0.9),
            )

    monkeypatch.setattr(main, "GeminiDocumentClient", FakeClient)
    decided: list[str] = []
    real_process = main._process_normalized_voucher

    def recording_process(**kw):
        decided.append(kw["lines"][0].voucher_id)
        return real_process(**kw)

    monkeypatch.setattr(main, "_process_normalized_voucher", recording_process)

    stats = {k: 0 for k in ("new_items", "updated_items", "approve_count", "disapprove_count",
                            "suspect_count", "technical_error_count", "documents_ai_read")}
    checker = main.VoucherChecker(cfg, db, rules, "run1", False, stats, emit=lambda _m: None)
    for i in range(4):
        img = tmp_path / f"bill{i}.png"
        Image.new("RGB", (50 + i, 50), color="white").save(img)
        att = DownloadedAttachment(
            voucher_id=f"vid-{i}", voucher_no=f"GPV/{i}", attachment_no="1", original_filename=img.name,
            saved_filename=img.name, local_path=str(img), file_extension="png",
            file_size_bytes=img.stat().st_size, sha256_hash=f"hash-{i}",
        )
        line = _sample_line(voucher_id=f"vid-{i}", voucher_no=f"GPV/{i}")
        line.source_hash = f"s{i}"
        checker.submit(f"[{i + 1}/4] GPV/{i}", [line], [att], "")
    checker.finish()

    assert stats["technical_error_count"] == 0, stats
    assert stats["documents_ai_read"] == 4
    assert decided == [f"vid-{i}" for i in range(4)]


def test_unchanged_voucher_is_skipped_without_gemini(tmp_path: Path, monkeypatch) -> None:
    from config import load_config
    from database.database import VoucherDatabase
    from modules.master_rules import create_master_rules_workbook, load_expense_rules
    from tests.test_voucher_validator import _sample_line

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    cfg = load_config()
    create_master_rules_workbook(tmp_path / "rules.xlsx")
    rules = load_expense_rules(tmp_path / "rules.xlsx")
    db = VoucherDatabase(tmp_path / "u.db")
    stats = {k: 0 for k in ("new_items", "updated_items", "approve_count", "disapprove_count",
                            "suspect_count", "technical_error_count", "documents_ai_read")}
    line = _sample_line()
    line.source_hash = "h"
    log: list[str] = []
    for _ in range(2):
        checker = main.VoucherChecker(cfg, db, rules, "r", False, stats, emit=log.append)
        checker.submit("[1/1] GPV/100", [line], [], "")
        checker.finish()
    assert stats["new_items"] == 1
    assert any("unchanged since last run, skipped" in m for m in log)


def test_one_failing_check_does_not_stop_the_run(fake_erp) -> None:
    fake_erp.fail_check_on = "v2"
    log: list[str] = []
    res = main.run_verification("20-Nov-2026", "27-Nov-2026", progress=log.append)
    assert res["ok"] is True
    assert fake_erp.checked == ["v1", "v3", "v4", "v5"]
    assert res["stats"]["technical_error_count"] == 1
    assert any("GPV/2: check failed - boom" in m for m in log)


def test_download_failure_is_isolated_to_that_voucher(fake_erp, monkeypatch) -> None:
    real_download = main.download_voucher_attachments

    def flaky(page, cfg, voucher):
        if voucher.voucher_id == "v3":
            raise RuntimeError("popup did not open")
        return real_download(page, cfg, voucher)

    monkeypatch.setattr(main, "download_voucher_attachments", flaky)
    res = main.run_verification("20-Nov-2026", "27-Nov-2026", progress=lambda _m: None)
    assert res["ok"] is True
    assert fake_erp.checked == ["v1", "v2", "v3", "v4", "v5"]  # v3 still checked, as SUSPECT upstream


def test_erp_halt_still_saves_vouchers_already_downloaded(fake_erp) -> None:
    fake_erp.halt_download_on = "v4"
    res = main.run_verification("20-Nov-2026", "27-Nov-2026", progress=lambda _m: None)
    assert res["ok"] is False
    assert "Session expired" in res["error"]
    assert fake_erp.checked == ["v1", "v2", "v3"]
    assert res["stats"]["technical_error_count"] == 1


def test_tour_run_uses_tour_pages_and_normaliser(fake_erp, monkeypatch) -> None:
    from erp.fetch_tour_vouchers import filter_tour_vouchers, parse_tour_list_html

    seen = {}
    real_fetch = main.fetch_vouchers_bulk

    def fetch(page, cfg, **kw):
        seen["filter_fn"], seen["list_parser"] = kw.get("filter_fn"), kw.get("list_parser")
        return real_fetch(page, cfg, **kw)

    monkeypatch.setattr(main, "fetch_vouchers_bulk", fetch)
    monkeypatch.setattr(main, "fetch_tour_detail_isolated", lambda page, cfg, s, inspect_dom=False: (s, ""))
    monkeypatch.setattr(main, "fetch_voucher_detail_isolated",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("cash detail page opened in a tour run")))
    tour_normalised = []
    monkeypatch.setattr(main, "normalize_tour_record",
                        lambda v, tada: tour_normalised.append(v.voucher_id) or [SimpleNamespace(voucher_id=v.voucher_id, voucher_no=v.voucher_no)])
    log: list[str] = []
    res = main.run_verification("04-Dec-2026", "04-Dec-2026", progress=log.append, voucher_kind="tour")
    assert res["ok"] is True
    assert seen == {"filter_fn": filter_tour_vouchers, "list_parser": parse_tour_list_html}
    assert tour_normalised == [f"v{i}" for i in range(1, 6)]
    assert any("Tour Expense vouchers" in m for m in log)

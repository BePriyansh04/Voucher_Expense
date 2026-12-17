"""Main CLI orchestrator for Desire Energy AI Expense Voucher Verification Agent."""

from __future__ import annotations

import argparse
import logging
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from config import AppConfig, load_config, setup_logging
from database.database import VoucherDatabase, compute_dict_hash
from erp.erp_client import ERPError, erp_browser_session, retry_on_network_error
from erp.fetch_attachments import DownloadedAttachment, download_voucher_attachments
from erp.fetch_tour_vouchers import fetch_tour_detail_isolated, filter_tour_vouchers, parse_tour_list_html
from erp.fetch_vouchers import VoucherRecord, fetch_voucher_detail_isolated, fetch_vouchers_bulk
from erp.login import login_to_erp
from modules.ai_verifier import (
    PreparedDocuments,
    VoucherEvidenceBundle,
    analyze_voucher_attachments,
    build_voucher_context,
    prepare_voucher_documents,
)
from modules.gemini_client import GeminiDocumentClient
from modules.data_processor import NormalizedVoucherLine, load_erp_export_rows, normalize_voucher_record
from modules.tada_rules import load_tada_rules, register_tour_rules
from modules.tour_processor import normalize_tour_record

TADA_MASTER_NAME = "TADA_Rules_Master.xlsx"
from modules.decision_engine import decide_voucher_line
from modules import memory_guard
from modules.excel_report import build_report_rows_from_db, generate_verification_report
from modules.memory_guard import MemoryGuard, RunStopper
from modules.master_rules import ExpenseRules, create_master_rules_workbook, load_expense_rules
from modules.voucher_validator import validate_voucher_line

logger = logging.getLogger(__name__)

# Bump whenever parsing, validation or decision logic changes. It is part of the
# incremental hash, so a logic change reprocesses affected lines on the next run
# without anyone having to remember --force-reprocess (spec section 13.5).
ENGINE_VERSION = "3"


def engine_version(rules: ExpenseRules, cfg: AppConfig) -> str:
    """Version string stored per line: policy + engine + AI reader in use."""
    ai = cfg.gemini.model if (cfg.gemini.enabled and cfg.gemini.api_key) else "off"
    return f"{rules.policy_version} | engine {ENGINE_VERSION} | AI {ai}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Desire Energy AI Expense Voucher Verification Agent (Recommendation-Only)."
    )
    parser.add_argument("--from-date", help="Start date in dd-MMM-yyyy (default: 7 days ago).")
    parser.add_argument("--till-date", help="End date in dd-MMM-yyyy (default: today).")
    parser.add_argument("--max-vouchers", type=int, default=None, help="Optional cap on vouchers per run.")
    parser.add_argument(
        "--employee",
        default=None,
        help="Only this employee's vouchers: ERP code (e.g. 2572) or name as in iERP's Name list.",
    )
    parser.add_argument(
        "--voucher-kind",
        choices=["cash", "tour"],
        default="cash",
        help="cash = Cash Payment vouchers; tour = Tour Expense vouchers (TA/DA Policy).",
    )
    parser.add_argument("--force-reprocess", action="store_true", help="Reprocess all retrieved records.")
    parser.add_argument("--manual-login", action="store_true", help="Pause for manual login/MFA in browser.")
    parser.add_argument(
        "--inspect-dom",
        action="store_true",
        help="Save DOM inventories of each page into logs/ for selector debugging.",
    )
    parser.add_argument(
        "--check-gemini",
        action="store_true",
        help="Verify GEMINI_API_KEY and GEMINI_MODEL work (sends no documents) and exit.",
    )
    parser.add_argument(
        "--generate-master-only",
        action="store_true",
        help="Create/refresh master/Expense_Rules_Master.xlsx and exit.",
    )
    parser.add_argument(
        "--offline-export",
        type=Path,
        default=None,
        help="Optional path to an ERP Excel export for offline validation/testing only.",
    )
    return parser.parse_args()


def _line_decisions(
    cfg: AppConfig,
    db: VoucherDatabase,
    rules: ExpenseRules,
    lines: list[NormalizedVoucherLine],
    att_hashes: list[str],
    force_reprocess: bool,
) -> list[tuple[NormalizedVoucherLine, bool, str]]:
    """Which lines of this voucher need (re)checking, and why."""
    run_version = engine_version(rules, cfg)
    out: list[tuple[NormalizedVoucherLine, bool, str]] = []
    for line in lines:
        needed, reason = db.needs_processing(
            voucher_id=line.voucher_id,
            line_no=line.line_no,
            source_hash=line.source_hash,
            attachment_hashes=att_hashes,
            policy_version=run_version,
            force_reprocess=force_reprocess,
        )
        out.append((line, needed, reason))
    return out


def _process_normalized_voucher(
    cfg: AppConfig,
    db: VoucherDatabase,
    rules: ExpenseRules,
    run_id: str,
    lines: list[NormalizedVoucherLine],
    downloaded_attachments: list[DownloadedAttachment],
    retrieval_error: str,
    force_reprocess: bool,
    stats: dict[str, int],
    progress: Callable[[str], None] | None = None,
    prepared: PreparedDocuments | None = None,
    gemini_client: GeminiDocumentClient | None = None,
) -> None:
    """Run incremental check, AI extraction, policy validation, decision, and SQLite persistence.

    `prepared` carries Gemini reads already started on a shared pool (live runs);
    without it the reads are started and awaited here.
    """
    run_version = engine_version(rules, cfg)
    att_hashes = [att.sha256_hash for att in downloaded_attachments if att.sha256_hash]
    line_decisions = _line_decisions(cfg, db, rules, lines, att_hashes, force_reprocess)

    if not any(needed for _, needed, _ in line_decisions) and not retrieval_error:
        logger.debug("Skipping unchanged voucher %s", lines[0].voucher_no or lines[0].voucher_id)
        return

    voucher_id = lines[0].voucher_id
    voucher_no = lines[0].voucher_no

    if retrieval_error:
        evidence = VoucherEvidenceBundle(
            voucher_id=voucher_id,
            voucher_no=voucher_no,
            technical_errors=[f"ERP retrieval error: {retrieval_error}"],
        )
    else:
        evidence = analyze_voucher_attachments(
            cfg=cfg,
            db=db,
            voucher_id=voucher_id,
            voucher_no=voucher_no,
            downloaded_attachments=downloaded_attachments,
            voucher_context=build_voucher_context(lines, rules),
            progress=progress,
            prepared=prepared,
            gemini_client=gemini_client,
        )
        stats["documents_ai_read"] = stats.get("documents_ai_read", 0) + evidence.ai_read_count

    historical_claims = db.get_known_historical_claims()

    for line, needed, reason in line_decisions:
        if not needed and not retrieval_error:
            continue

        if reason == "new":
            stats["new_items"] += 1
        else:
            stats["updated_items"] += 1

        if retrieval_error:
            stats["technical_error_count"] += 1
            stats["suspect_count"] += 1
            db.save_line_item_result(
                run_id=run_id,
                change_reason="erp_retrieval_error",
                item_data={
                    **line.to_dict(),
                    "attachment_hashes": att_hashes,
                    "policy_version": run_version,
                    "processing_status": "ERROR",
                    "last_decision": "SUSPECT",
                    "decision_reason": f"ERP retrieval error: {retrieval_error}",
                    "detected_issues": [],
                    "uncertainties": [f"Technical error retrieving voucher from ERP: {retrieval_error}"],
                    "required_action": "Retry ERP retrieval or inspect voucher manually.",
                    "validation_results": {},
                    "gemini_analysis_ref": evidence.gemini_reference_path,
                    "gemini_model": cfg.gemini.model,
                    "error_message": retrieval_error,
                },
            )
            continue

        val_report = validate_voucher_line(
            line=line,
            evidence=evidence,
            rules=rules,
            historical_claims=historical_claims,
            voucher_line_count=len(lines),
        )
        decision = decide_voucher_line(val_report)

        if evidence.technical_errors:
            stats["technical_error_count"] += len(evidence.technical_errors)

        if decision.final_decision == "APPROVE":
            stats["approve_count"] += 1
        elif decision.final_decision == "DISAPPROVE":
            stats["disapprove_count"] += 1
        else:
            stats["suspect_count"] += 1

        val_dict = {
            k: {"status": v.status, "issues": v.issues, "uncertainties": v.uncertainties}
            for k, v in val_report.all_checks().items()
        }
        proc_status = "ERROR" if evidence.technical_errors else decision.overall_validation_status

        db.save_line_item_result(
            run_id=run_id,
            change_reason=reason,
            item_data={
                **line.to_dict(),
                "attachment_hashes": att_hashes,
                "policy_version": run_version,
                "processing_status": proc_status,
                "last_decision": decision.final_decision,
                "decision_reason": decision.decision_reason,
                "detected_issues": decision.detected_issues,
                "uncertainties": decision.uncertainties,
                "required_action": decision.required_action,
                "validation_results": val_dict,
                "gemini_analysis_ref": evidence.gemini_reference_path,
                "gemini_model": cfg.gemini.model,
                "error_message": "; ".join(evidence.technical_errors),
            },
        )


ProgressFn = Callable[[str], None]


class VoucherChecker:
    """Checks downloaded vouchers in the background while the browser keeps going.

    Three stages, so the slow part (Gemini) never waits on anything it doesn't need:
      prepare  (2 threads)  - skip unchanged vouchers, read files, start Gemini calls;
      gemini   (N threads)  - Gemini reads for MANY vouchers at once (max_concurrency);
      decide   (1 thread)   - policy checks + DB writes, strictly in download order,
                              so duplicate detection sees every earlier voucher first.

    `submit` returns at once. A voucher whose check crashes is logged and counted
    as a technical error; the rest of the run continues (spec section 15).
    """

    def __init__(
        self,
        cfg: AppConfig,
        db: VoucherDatabase,
        rules: ExpenseRules,
        run_id: str,
        force_reprocess: bool,
        stats: dict[str, int],
        emit: ProgressFn,
    ) -> None:
        self._cfg, self._db, self._rules, self._force = cfg, db, rules, force_reprocess
        self._client = GeminiDocumentClient(cfg.gemini)  # one HTTP client for the whole run
        self._kw = dict(cfg=cfg, db=db, rules=rules, run_id=run_id, force_reprocess=force_reprocess, stats=stats)
        self._stats = stats
        self._emit = emit
        self._gemini_pool = ThreadPoolExecutor(max_workers=max(1, cfg.gemini.max_concurrency), thread_name_prefix="gemini")
        self._prep_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="voucher-prep")
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voucher-check")
        self._futures: list[tuple[str, Future]] = []

    def _prepare(
        self, lines: list[NormalizedVoucherLine], atts: list[DownloadedAttachment], err: str
    ) -> tuple[bool, PreparedDocuments | None]:
        """(needs_work, prepared). Gemini calls are submitted here, not awaited."""
        if not lines:
            return False, None
        if err:
            return True, None  # recorded as SUSPECT with the retrieval error; nothing to read
        att_hashes = [a.sha256_hash for a in atts if a.sha256_hash]
        if not any(n for _, n, _ in _line_decisions(self._cfg, self._db, self._rules, lines, att_hashes, self._force)):
            return False, None
        prepared = prepare_voucher_documents(
            self._cfg, self._db, lines[0].voucher_id, lines[0].voucher_no, atts,
            self._client, self._gemini_pool,
            voucher_context=build_voucher_context(lines, self._rules),
            progress=self._emit,
        )
        return True, prepared

    def _check(
        self,
        label: str,
        lines: list[NormalizedVoucherLine],
        atts: list[DownloadedAttachment],
        err: str,
        prep: Future,
    ) -> None:
        needs_work, prepared = prep.result()
        if not needs_work:
            if lines:
                self._emit(f"{label}: unchanged since last run, skipped.")
            return
        _process_normalized_voucher(
            lines=lines,
            downloaded_attachments=atts,
            retrieval_error=err,
            progress=self._emit,
            prepared=prepared,
            gemini_client=self._client,
            **self._kw,
        )
        self._emit(f"{label}: checked.")

    def submit(
        self, label: str, lines: list[NormalizedVoucherLine], atts: list[DownloadedAttachment], err: str
    ) -> None:
        prep = self._prep_pool.submit(self._prepare, lines, atts, err)
        self._futures.append((label, self._pool.submit(self._check, label, lines, atts, err, prep)))

    def pending(self) -> int:
        return sum(1 for _label, fut in self._futures if not fut.done())

    def abandon(self) -> None:
        """Drop whatever has not started and shut down. For a cancelled run.

        Checks that have already begun are waited for - a thread cannot be
        taken off the CPU mid-write - but nothing new is started. Their rows
        are discarded afterwards anyway; letting them finish first is what
        makes sure the discard catches them.
        """
        for _label, fut in self._futures:
            fut.cancel()
        self._futures.clear()
        for pool in (self._prep_pool, self._gemini_pool, self._pool):
            pool.shutdown(wait=True, cancel_futures=True)

    def finish(self) -> None:
        """Wait for every queued voucher, then shut the worker down. Safe to call twice."""
        left = self.pending()
        if left:
            self._emit(f"All vouchers downloaded. Finishing checks on {left} voucher(s)...")
        for label, fut in self._futures:
            try:
                fut.result()
            except Exception as exc:  # noqa: BLE001 - one bad voucher must not sink the run
                logger.exception("Checking %s failed: %s", label, exc)
                self._stats["technical_error_count"] += 1
                self._emit(f"{label}: check failed - {exc}")
        self._futures.clear()
        self._pool.shutdown(wait=True)
        self._prep_pool.shutdown(wait=True)
        self._gemini_pool.shutdown(wait=True)


RUN_REPORT_NAME = "Voucher_Verification_Report.xlsx"
ALL_REPORT_NAME = "Voucher_Verification_All.xlsx"
TOUR_RUN_REPORT_NAME = "Tour_Expense_Verification_Report.xlsx"
TOUR_ALL_REPORT_NAME = "Tour_Expense_Verification_All.xlsx"


def _write_reports(
    cfg: AppConfig,
    run_voucher_ids: set[str],
    emit: ProgressFn,
    report_name: str | None = None,
    voucher_kind: str = "cash",
) -> Path:
    """Write this run's report (what the UI downloads) and the full-history report.

    Cash Payment and Tour Expense reports are written to separate Excel workbooks
    so Cash Payment and Tour Expense vouchers are never merged together.
    Human Review entries typed into either file are carried into both.
    """
    kind = "tour" if str(voucher_kind).lower().startswith("tour") else "cash"
    default_run_name = TOUR_RUN_REPORT_NAME if kind == "tour" else RUN_REPORT_NAME
    all_name = TOUR_ALL_REPORT_NAME if kind == "tour" else ALL_REPORT_NAME

    out = cfg.paths.output_dir
    # Queued web runs each get their own file (output/runs/...), so one user's
    # report is never overwritten by the next person's run.
    run_path = (out / "runs" / report_name) if report_name else out / default_run_name
    all_path = out / all_name
    reviews_from = [out / default_run_name, all_path, run_path]

    emit(f"Building {'Tour Expense' if kind == 'tour' else 'Cash Payment'} Excel report...")
    all_rows, all_atts = build_report_rows_from_db(cfg.paths.database_path, voucher_kind=kind)
    generate_verification_report(
        all_path, rows=all_rows, attachment_rows=all_atts, review_sources=reviews_from, voucher_kind=kind
    )

    run_rows, run_atts = build_report_rows_from_db(
        cfg.paths.database_path, voucher_ids=run_voucher_ids, voucher_kind=kind
    )
    report_path = generate_verification_report(
        run_path, rows=run_rows, attachment_rows=run_atts, review_sources=reviews_from, voucher_kind=kind
    )
    if report_name:
        generate_verification_report(
            out / default_run_name,
            rows=run_rows,
            attachment_rows=run_atts,
            review_sources=reviews_from,
            voucher_kind=kind,
        )
    emit(
        f"Report ready: {report_path.name} ({len(run_rows)} line item(s) from this run). "
        f"All {len(all_rows)} {'Tour Expense' if kind == 'tour' else 'Cash Payment'} line item(s) checked so far: {all_path.name}."
    )
    return report_path


def _download_batch(
    page: Any,
    cfg: AppConfig,
    kind: str,
    rules: ExpenseRules,
    checker: "VoucherChecker",
    stats: dict[str, int],
    emit: ProgressFn,
    *,
    summaries: list[Any],
    start: int,
    count: int,
    inspect_dom: bool,
    guard: RunStopper | MemoryGuard | None = None,
) -> int:
    """Open, download and queue vouchers start+1 .. start+count, reusing one
    browser page throughout. Returns the index reached, so the caller can decide
    whether to recycle the browser and carry on.

    `count` of 0 means "all the rest".
    """
    total = len(summaries)
    end = total if not count else min(total, start + count)
    for idx in range(start + 1, end + 1):
        # Checked between vouchers, where stopping is clean: the browser is
        # idle, nothing is half-downloaded, and the checker can still finish
        # what it has queued.
        if guard is not None and guard.should_stop():
            if getattr(guard, "stopped_by", "") == "cancel":
                emit(f"Stop requested; stopping after {idx - 1} voucher(s).")
            else:
                emit(f"Memory is nearly full ({memory_guard.describe()}); stopping after {idx - 1} voucher(s).")
            return -(idx - 1) - 1  # negative marks "stopped early"; see run_verification
        summary = summaries[idx - 1]
        if kind == "tour":
            voucher, err = fetch_tour_detail_isolated(page, cfg, summary, inspect_dom=inspect_dom)
        else:
            voucher, err = fetch_voucher_detail_isolated(page, cfg, summary, inspect_dom=inspect_dom)
        label = voucher.voucher_no or voucher.voucher_id
        downloaded_atts: list[DownloadedAttachment] = []
        att_err = err

        if err:
            emit(f"Download [{idx}/{total}] {label}: ERP retrieval error - {err}")
        else:
            try:
                emit(f"Download [{idx}/{total}] {label}: fetching supporting documents...")
                downloaded_atts = retry_on_network_error(
                    f"Attachments for {label}",
                    lambda: download_voucher_attachments(page, cfg, voucher),
                    on_retry=emit,
                )
                stats["attachments_downloaded"] += len(downloaded_atts)
                emit(
                    f"Download [{idx}/{total}] {label}: {len(downloaded_atts)} supporting "
                    f"document(s) downloaded, queued for checking."
                )
            except Exception as exc:
                logger.exception("Attachment download failed for %s: %s", label, exc)
                att_err = str(exc)
                emit(f"Download [{idx}/{total}] {label}: attachment download failed - {exc}")

        checker.submit(
            f"Check [{idx}/{total}] {label}",
            normalize_tour_record(voucher, rules.tada) if kind == "tour" else normalize_voucher_record(voucher),
            downloaded_atts,
            att_err,
        )
    return end


def _unpack_batch_result(value: int) -> tuple[int, bool]:
    """_download_batch returns the index it reached, or a negative number when
    the memory guard stopped it. Negative keeps the two facts in one return
    value without every caller unpacking a tuple it does not care about."""
    if value < 0:
        return -value - 1, True
    return value, False


def _noop_progress(_message: str) -> None:
    """Default progress sink for the CLI, which logs and prints separately."""


def run_verification(
    from_date: str | None = None,
    till_date: str | None = None,
    max_vouchers: int | None = None,
    force_reprocess: bool = False,
    manual_login: bool = False,
    offline_export: Path | None = None,
    inspect_dom: bool = False,
    progress: ProgressFn | None = None,
    report_name: str | None = None,
    voucher_kind: str = "cash",
    employee: str | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run one end-to-end verification pass and return a result summary.

    `voucher_kind` is "cash" (Cash Payment vouchers) or "tour" (Tour Expense
    vouchers, checked against the TA/DA Policy as well).
    `employee` (ERP code like "2572" or a name) limits the run to that one
    employee's vouchers via iERP's own Name filter; blank = all employees.

    This is the single entry point used by BOTH the CLI and the web UI, so the
    browser-triggered run and the scheduled run do exactly the same work.

    `progress` receives short human-readable status lines as the run proceeds.
    `cancelled` is asked, between vouchers, whether the person who started this
    run has since stopped it. A cancelled run discards its own partial results
    so that starting again begins from the first voucher.
    """
    emit = progress or _noop_progress

    cfg = load_config()
    setup_logging(cfg.paths.logs_dir)

    if not cfg.paths.master_rules_path.exists():
        create_master_rules_workbook(cfg.paths.master_rules_path)
    rules = load_expense_rules(cfg.paths.master_rules_path)
    register_tour_rules(rules, load_tada_rules(cfg.paths.master_rules_path.parent / TADA_MASTER_NAME))
    kind = "tour" if str(voucher_kind).lower().startswith("tour") else "cash"
    kind_label = "Tour Expense" if kind == "tour" else "Cash Payment"
    db = VoucherDatabase(cfg.paths.database_path)

    today = datetime.now()
    from_date = from_date or (today - timedelta(days=7)).strftime(cfg.erp.date_format)
    till_date = till_date or today.strftime(cfg.erp.date_format)

    run_id = str(uuid.uuid4())[:12]
    db.start_run(run_id, from_date=from_date, till_date=till_date)
    who = f" of employee {employee.strip()}" if employee and employee.strip() else ""
    emit(f"Run {run_id} started for {kind_label} vouchers{who}, {from_date} to {till_date}.")

    stats: dict[str, int] = {
        "vouchers_retrieved": 0,
        "new_items": 0,
        "updated_items": 0,
        "attachments_downloaded": 0,
        "approve_count": 0,
        "disapprove_count": 0,
        "suspect_count": 0,
        "technical_error_count": 0,
        "documents_ai_read": 0,
    }
    error_message = ""
    stopped_note = ""
    was_cancelled = False
    run_voucher_ids: set[str] = set()

    if cfg.gemini.enabled and cfg.gemini.api_key:
        emit(f"AI document reading ON ({cfg.gemini.model}).")
    elif cfg.gemini.enabled:
        emit("AI document reading is enabled but GEMINI_API_KEY is empty: supportings will be marked SUSPECT.")
    else:
        emit("AI document reading OFF (ENABLE_GEMINI_API=false): supportings are not read.")

    if offline_export:
        emit(f"Loading offline ERP export: {offline_export.name}")
        lines = load_erp_export_rows(offline_export)
        by_voucher: dict[str, list[NormalizedVoucherLine]] = {}
        for ln in lines:
            by_voucher.setdefault(ln.voucher_id, []).append(ln)
        stats["vouchers_retrieved"] = len(by_voucher)
        run_voucher_ids.update(by_voucher)
        emit(f"Found {len(by_voucher)} vouchers in the export.")
        for idx, (_vid, v_lines) in enumerate(by_voucher.items(), start=1):
            emit(f"[{idx}/{len(by_voucher)}] Verifying voucher {v_lines[0].voucher_no or _vid}")
            _process_normalized_voucher(
                cfg=cfg,
                db=db,
                rules=rules,
                run_id=run_id,
                lines=v_lines,
                downloaded_attachments=[],
                retrieval_error="",
                force_reprocess=force_reprocess,
                stats=stats,
                progress=emit,
            )
    else:
        # Two stages run side by side:
        #   this thread   - drives the browser: open each voucher, download its files;
        #   checker thread - Gemini reading, policy checks, DB writes, one voucher at a time.
        # Gemini calls are network waits, so they overlap with iERP page loads and the
        # run takes about as long as iERP alone. The checker is a single thread, so
        # vouchers are still checked in order and duplicate detection sees every
        # earlier voucher before the next one, exactly as in a sequential run.
        # 0 means "one browser for the whole run", which is what a laptop with
        # memory to spare should do.
        batch_size = max(0, cfg.erp.restart_browser_every)
        done, total = 0, 0
        stopped_early = False
        stopped_note = ""
        memory = MemoryGuard(cfg.erp.memory_stop_percent / 100)
        guard = RunStopper(memory, cancelled)
        if memory.enabled:
            logger.info("Memory guard on: will stop the run at %d%% of the container limit (now %s).",
                        cfg.erp.memory_stop_percent, memory_guard.describe())
        summaries: list[Any] = []
        checker = VoucherChecker(
            cfg=cfg,
            db=db,
            rules=rules,
            run_id=run_id,
            force_reprocess=force_reprocess,
            stats=stats,
            emit=emit,
        )
        try:
            emit("Opening browser session...")
            with erp_browser_session(cfg) as (_context, page):
                emit(f"Logging in to Desire iERP as {cfg.erp.username or '(no username set)'}...")
                login_to_erp(page, cfg, manual_login=manual_login)
                emit(f"Login successful. Filtering {kind_label} vouchers by date...")

                summaries, _ = fetch_vouchers_bulk(
                    page,
                    cfg,
                    from_date=from_date,
                    till_date=till_date,
                    max_vouchers=max_vouchers,
                    inspect_dom=inspect_dom,
                    progress=emit,
                    fetch_details=False,
                    filter_fn=filter_tour_vouchers if kind == "tour" else None,
                    list_parser=parse_tour_list_html if kind == "tour" else None,
                    employee=employee,
                )
                stats["vouchers_retrieved"] = len(summaries)
                run_voucher_ids.update(s.voucher_id for s in summaries)
                emit(f"Retrieved {len(summaries)} vouchers for {from_date} to {till_date}.")

                # One visit per voucher: open its page, read the header, then click
                # through to its files from that same page.
                total = len(summaries)
                if total:
                    emit(
                        "Downloading and checking run side by side, so 'Download' and 'Check' "
                        "lines interleave: Download 5 can appear before Check 3. Every voucher "
                        "is still checked, in order."
                    )
                done = _download_batch(
                    page, cfg, kind, rules, checker, stats, emit,
                    summaries=summaries, start=0, count=batch_size, inspect_dom=inspect_dom,
                    guard=guard,
                )
                done, stopped_early = _unpack_batch_result(done)

            # Chromium's memory grows with every page it loads - measured at
            # 10-12 MB per voucher - so a long run on a small instance ends up
            # killed by the host for using too much. Closing the browser gives
            # all of it back; the price is one more login per batch. Vouchers
            # already done are saved, and the checker thread carries on working
            # through the restart.
            while done < total and not stopped_early:
                emit(
                    f"Restarting the browser to release memory ({done} of {total} vouchers done). "
                    "Nothing is lost; this is how a long run fits on a small server."
                )
                with erp_browser_session(cfg) as (_context, page):
                    emit("Logging back in to Desire iERP...")
                    login_to_erp(page, cfg, manual_login=manual_login)
                    done = _download_batch(
                        page, cfg, kind, rules, checker, stats, emit,
                        summaries=summaries, start=done, count=batch_size, inspect_dom=inspect_dom,
                        guard=guard,
                    )
                    done, stopped_early = _unpack_batch_result(done)

            if stopped_early and guard.stopped_by == "cancel":
                was_cancelled = True
                emit(f"Stopping at your request after {done} of {total} voucher(s). "
                     "Finishing the checks already under way, then discarding them...")
            elif stopped_early:
                stopped_note = guard.reason() + (
                    f" {done} of {total} vouchers were checked - run the same dates again to carry on "
                    "from there." if done < total else ""
                )
                emit(stopped_note)

            # Browser is closed here; only checking can still be in progress.
            checker.finish()

        except ERPError as exc:
            logger.error("ERP execution halted: %s", exc)
            error_message = str(exc)
            # Vouchers already downloaded are still checked and saved.
            checker.finish()
            stats["technical_error_count"] += 1
            db.finish_run(run_id, stats)
            emit(f"Run halted: {exc}")
            return {
                "run_id": run_id,
                "ok": False,
                "from_date": from_date,
                "till_date": till_date,
                "stats": stats,
                "report_path": "",
                "error": error_message,
            }
        except Exception:
            if cancelled is not None and cancelled():
                # Not a failure: Stop killed the browser out from under this
                # call on purpose, so whatever Playwright raised is the sound
                # of the run being ended, not of iERP going wrong.
                was_cancelled = True
                emit("Stopped: the browser was closed at your request.")
                checker.abandon()
            else:
                # Unexpected browser failure: save what was already downloaded,
                # then fail.
                checker.finish()
                raise

    db.finish_run(run_id, stats)

    if was_cancelled:
        # The user did not want this work, so it is not kept. Leaving the
        # partial results would make the next run skip every voucher this one
        # had already reached, which is the opposite of starting again. The
        # checker is stopped before this point either way, so nothing can write
        # a row after the delete and survive it.
        discarded = db.discard_run(run_id)
        reached = f"after {done} of {total} voucher(s)" if total else "before any voucher was checked"
        stopped_note = (
            f"Stopped at your request {reached}. {discarded} checked line(s) from this run "
            "were discarded, so running again starts from the first voucher."
        )
        emit(stopped_note)
        # No report: it would describe work that has just been discarded.
        return {
            "run_id": run_id,
            "ok": True,
            "cancelled": True,
            "from_date": from_date,
            "till_date": till_date,
            "stats": stats,
            "report_path": "",
            "error": "",
            "notice": stopped_note,
        }

    report_path = _write_reports(
        cfg, run_voucher_ids, emit, report_name=report_name, voucher_kind=kind
    )

    return {
        "run_id": run_id,
        "ok": True,
        "from_date": from_date,
        "till_date": till_date,
        "stats": stats,
        "report_path": str(report_path),
        "error": "",
        "cancelled": False,
        # Set when the memory guard ended the run early. Not an error: the
        # vouchers it did reach are checked and in the report, and saying so
        # is the whole point of stopping instead of being killed.
        "notice": stopped_note,
    }


def run_pipeline(args: argparse.Namespace) -> int:
    if args.check_gemini:
        res = GeminiDocumentClient(load_config().gemini).check_connection()
        print(f"Model: {res['model']}  enabled: {res['enabled']}  key set: {res['api_key_set']}")
        print(("OK - " if res["ok"] else "FAILED - ") + str(res["message"]))
        return 0 if res["ok"] else 1

    if args.generate_master_only:
        cfg = load_config()
        out = create_master_rules_workbook(cfg.paths.master_rules_path, overwrite=True)
        print(f"Generated Expense Rules Master workbook: {out}")
        return 0

    result = run_verification(
        from_date=args.from_date,
        till_date=args.till_date,
        max_vouchers=args.max_vouchers,
        force_reprocess=args.force_reprocess,
        manual_login=args.manual_login,
        offline_export=args.offline_export,
        inspect_dom=args.inspect_dom,
        progress=lambda msg: print(f"  {msg}"),
        voucher_kind=args.voucher_kind,
        employee=args.employee,
    )
    stats = result["stats"]

    print("\n========================================")
    print("DESIRE ENERGY - AI VOUCHER VERIFICATION")
    print("========================================\n")
    print(f"Vouchers Retrieved: {stats['vouchers_retrieved']}")
    print(f"New Line Items: {stats['new_items']}")
    print(f"Updated Line Items: {stats['updated_items']}")
    print(f"Attachments Downloaded: {stats['attachments_downloaded']}")
    print(f"Supportings Read by AI: {stats.get('documents_ai_read', 0)}\n")
    print(f"APPROVE: {stats['approve_count']}")
    print(f"DISAPPROVE: {stats['disapprove_count']}")
    print(f"SUSPECT: {stats['suspect_count']}\n")
    print(f"Technical Errors: {stats['technical_error_count']}\n")
    if not result["ok"]:
        print(f"Run failed: {result['error']}\n")
        return 1
    print(f"Report Generated:\n{result['report_path']}\n")
    print("========================================\n")
    return 0


def main() -> int:
    args = parse_args()
    return run_pipeline(args)


if __name__ == "__main__":
    raise SystemExit(main())

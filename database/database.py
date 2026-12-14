"""SQLAlchemy database abstraction layer supporting SQLite (MVP) and PostgreSQL (production)."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Column,
    Float,
    Integer,
    MetaData,
    Table,
    Text,
    and_,
    create_engine,
    delete,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def compute_dict_hash(payload: Any) -> str:
    """Compute deterministic SHA-256 hash for a JSON-serializable object."""
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


metadata = MetaData()

voucher_line_items_tbl = Table(
    "voucher_line_items",
    metadata,
    Column("voucher_id", Text, primary_key=True),
    Column("line_no", Integer, primary_key=True),
    Column("voucher_no", Text, nullable=False),
    Column("employee_id", Text),
    Column("employee_name", Text),
    Column("project_name", Text),
    Column("voucher_date", Text),
    Column("submission_date", Text),
    Column("line_date", Text),
    Column("expense_group", Text),
    Column("expense_subgroup", Text),
    Column("amt_before_gst", Float),
    Column("cgst_per", Float),
    Column("sgst_per", Float),
    Column("igst_per", Float),
    Column("cgst_amt", Float),
    Column("sgst_amt", Float),
    Column("igst_amt", Float),
    Column("amount_including_tax", Float),
    Column("voucher_total_amount", Float),
    Column("payment_status", Text),
    Column("erp_workflow_status", Text),
    Column("remarks", Text),
    Column("supporting_doc_submitted", Text),
    Column("erp_updated_on", Text),
    Column("supporting_docs_url", Text),
    Column("voucher_url", Text),
    Column("voucher_kind", Text, default="Cash Payment"),
    Column("tour_json", Text),
    Column("source_hash", Text),
    Column("attachment_hashes_json", Text),
    Column("policy_version", Text),
    Column("processing_status", Text),
    Column("last_decision", Text),
    Column("decision_reason", Text),
    Column("detected_issues_json", Text),
    Column("uncertainties_json", Text),
    Column("required_action", Text),
    Column("validation_results_json", Text),
    Column("gemini_analysis_ref", Text),
    Column("error_message", Text),
    Column("last_processed_at", Text),
    Column("reviewer_decision", Text),
    Column("reviewer_name", Text),
    Column("reviewer_remarks", Text),
    Column("review_date", Text),
    Column("is_demo", Integer, default=0),
)

attachments_tbl = Table(
    "attachments",
    metadata,
    Column("voucher_id", Text, primary_key=True),
    Column("attachment_no", Text, primary_key=True),
    Column("sha256_hash", Text, primary_key=True),
    Column("voucher_no", Text),
    Column("original_filename", Text),
    Column("saved_filename", Text),
    Column("local_path", Text),
    Column("file_extension", Text),
    Column("file_size_bytes", Integer),
    Column("uploaded_on", Text),
    Column("uploaded_by", Text),
    Column("extracted_text", Text),
    Column("ocr_used", Integer, default=0),
    Column("gemini_json", Text),
    Column("gemini_model", Text),
    Column("extraction_error", Text),
    Column("extracted_at", Text),
    Column("is_demo", Integer, default=0),
)

processing_history_tbl = Table(
    "processing_history",
    metadata,
    Column("history_id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", Text, nullable=False),
    Column("voucher_id", Text, nullable=False),
    Column("line_no", Integer, nullable=False),
    Column("voucher_no", Text),
    Column("change_reason", Text),
    Column("source_hash", Text),
    Column("attachment_hashes_json", Text),
    Column("policy_version", Text),
    Column("gemini_model", Text),
    Column("validation_results_json", Text),
    Column("final_decision", Text),
    Column("decision_reason", Text),
    Column("detected_issues_json", Text),
    Column("uncertainties_json", Text),
    Column("required_action", Text),
    Column("processing_status", Text),
    Column("error_message", Text),
    Column("processed_at", Text, nullable=False),
)

runs_tbl = Table(
    "runs",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("started_at", Text, nullable=False),
    Column("finished_at", Text),
    Column("from_date", Text),
    Column("till_date", Text),
    Column("vouchers_retrieved", Integer, default=0),
    Column("new_items", Integer, default=0),
    Column("updated_items", Integer, default=0),
    Column("attachments_downloaded", Integer, default=0),
    Column("approve_count", Integer, default=0),
    Column("disapprove_count", Integer, default=0),
    Column("suspect_count", Integer, default=0),
    Column("technical_error_count", Integer, default=0),
)


def _normalize_db_url(db_target: Path | str) -> str:
    if isinstance(db_target, Path):
        db_target.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{db_target.as_posix()}"
    raw = str(db_target).strip()
    if "://" not in raw:
        path = Path(raw)
        path.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{path.as_posix()}"
    if raw.startswith("postgres://"):
        return raw.replace("postgres://", "postgresql+psycopg://", 1)
    return raw


class VoucherDatabase:
    """Manages SQLite or PostgreSQL state for voucher verification, human review, and audit history."""

    def __init__(self, db_target: Path | str) -> None:
        self.db_url = _normalize_db_url(db_target)
        self.db_path = Path(db_target) if isinstance(db_target, Path) else None
        connect_args = {"check_same_thread": False} if self.db_url.startswith("sqlite") else {}
        self.engine: Engine = create_engine(self.db_url, future=True, connect_args=connect_args)
        self._init_schema()

    def _init_schema(self) -> None:
        metadata.create_all(self.engine)
        # Lightweight forward migration for pre-existing SQLite databases
        if self.db_url.startswith("sqlite"):
            with self.engine.begin() as conn:
                cols = {
                    row[1]
                    for row in conn.execute(text("PRAGMA table_info(voucher_line_items)")).fetchall()
                }
                migrations = {
                    "voucher_total_amount": "ALTER TABLE voucher_line_items ADD COLUMN voucher_total_amount REAL DEFAULT 0.0",
                    "reviewer_decision": "ALTER TABLE voucher_line_items ADD COLUMN reviewer_decision TEXT DEFAULT ''",
                    "reviewer_name": "ALTER TABLE voucher_line_items ADD COLUMN reviewer_name TEXT DEFAULT ''",
                    "reviewer_remarks": "ALTER TABLE voucher_line_items ADD COLUMN reviewer_remarks TEXT DEFAULT ''",
                    "review_date": "ALTER TABLE voucher_line_items ADD COLUMN review_date TEXT DEFAULT ''",
                    "is_demo": "ALTER TABLE voucher_line_items ADD COLUMN is_demo INTEGER DEFAULT 0",
                    "supporting_docs_url": "ALTER TABLE voucher_line_items ADD COLUMN supporting_docs_url TEXT DEFAULT ''",
                    "voucher_url": "ALTER TABLE voucher_line_items ADD COLUMN voucher_url TEXT DEFAULT ''",
                    "voucher_kind": "ALTER TABLE voucher_line_items ADD COLUMN voucher_kind TEXT DEFAULT 'Cash Payment'",
                    "tour_json": "ALTER TABLE voucher_line_items ADD COLUMN tour_json TEXT DEFAULT ''",
                }
                for col_name, ddl in migrations.items():
                    if col_name not in cols:
                        conn.execute(text(ddl))

                att_cols = {
                    row[1]
                    for row in conn.execute(text("PRAGMA table_info(attachments)")).fetchall()
                }
                if "is_demo" not in att_cols:
                    conn.execute(text("ALTER TABLE attachments ADD COLUMN is_demo INTEGER DEFAULT 0"))

    def start_run(self, run_id: str, from_date: str = "", till_date: str = "") -> None:
        with self.engine.begin() as conn:
            conn.execute(
                runs_tbl.insert().values(
                    run_id=run_id,
                    started_at=utc_now_iso(),
                    from_date=from_date,
                    till_date=till_date,
                )
            )

    def discard_run(self, run_id: str) -> int:
        """Forget the line items a run wrote. Returns how many were removed.

        Used when the person who started a run stops it: they asked for the
        work not to happen, and a half-finished pass left in place would make
        the next run skip every voucher it had already reached. Only the stored
        decisions go - the Excel reports of earlier runs are separate files and
        are not touched.

        A line this run re-checked that an earlier run had also checked is
        removed too, because the row holds one result, not a history. It is
        recomputed the next time that voucher is seen.

        voucher_line_items holds only the latest result per line and does not
        say which run wrote it, so the lines to forget are read from
        processing_history, which does.
        """
        with self.engine.begin() as conn:
            touched = conn.execute(
                select(processing_history_tbl.c.voucher_id, processing_history_tbl.c.line_no)
                .where(processing_history_tbl.c.run_id == run_id)
            ).all()
            removed = 0
            for voucher_id, line_no in {(v, n) for v, n in touched}:
                removed += int(conn.execute(
                    delete(voucher_line_items_tbl).where(
                        and_(
                            voucher_line_items_tbl.c.voucher_id == voucher_id,
                            voucher_line_items_tbl.c.line_no == line_no,
                        )
                    )
                ).rowcount or 0)
            conn.execute(delete(processing_history_tbl).where(processing_history_tbl.c.run_id == run_id))
        logger.info("Discarded %d line item(s) from cancelled run %s.", removed, run_id)
        return removed

    def finish_run(self, run_id: str, stats: dict[str, int]) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                runs_tbl.update()
                .where(runs_tbl.c.run_id == run_id)
                .values(
                    finished_at=utc_now_iso(),
                    vouchers_retrieved=stats.get("vouchers_retrieved", 0),
                    new_items=stats.get("new_items", 0),
                    updated_items=stats.get("updated_items", 0),
                    attachments_downloaded=stats.get("attachments_downloaded", 0),
                    approve_count=stats.get("approve_count", 0),
                    disapprove_count=stats.get("disapprove_count", 0),
                    suspect_count=stats.get("suspect_count", 0),
                    technical_error_count=stats.get("technical_error_count", 0),
                )
            )

    def needs_processing(
        self,
        voucher_id: str,
        line_no: int,
        source_hash: str,
        attachment_hashes: list[str],
        policy_version: str,
        force_reprocess: bool = False,
    ) -> tuple[bool, str]:
        """Determine whether a voucher line item requires (re)processing."""
        if force_reprocess:
            return True, "forced_reprocess"

        with self.engine.connect() as conn:
            row = conn.execute(
                select(
                    voucher_line_items_tbl.c.source_hash,
                    voucher_line_items_tbl.c.attachment_hashes_json,
                    voucher_line_items_tbl.c.policy_version,
                    voucher_line_items_tbl.c.processing_status,
                ).where(
                    and_(
                        voucher_line_items_tbl.c.voucher_id == voucher_id,
                        voucher_line_items_tbl.c.line_no == line_no,
                    )
                )
            ).mappings().first()

        if row is None:
            return True, "new"
        if row["processing_status"] == "ERROR":
            return True, "previous_technical_error"
        if row["source_hash"] != source_hash:
            return True, "source_changed"
        if json.loads(row["attachment_hashes_json"] or "[]") != sorted(attachment_hashes):
            return True, "attachments_changed"
        if (row["policy_version"] or "") != policy_version:
            return True, "policy_version_changed"
        return False, "unchanged"

    def get_cached_attachment_analysis(
        self, voucher_id: str, attachment_no: str, sha256_hash: str
    ) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(
                    attachments_tbl.c.extracted_text,
                    attachments_tbl.c.ocr_used,
                    attachments_tbl.c.gemini_json,
                    attachments_tbl.c.gemini_model,
                    attachments_tbl.c.extraction_error,
                    attachments_tbl.c.extracted_at,
                ).where(
                    and_(
                        attachments_tbl.c.voucher_id == voucher_id,
                        attachments_tbl.c.attachment_no == str(attachment_no),
                        attachments_tbl.c.sha256_hash == sha256_hash,
                    )
                )
            ).mappings().first()
        if row is None or not row["gemini_json"]:
            return None
        return {
            "extracted_text": row["extracted_text"] or "",
            "ocr_used": bool(row["ocr_used"]),
            "gemini_data": json.loads(row["gemini_json"]),
            "gemini_model": row["gemini_model"] or "",
            "extraction_error": row["extraction_error"] or "",
            "extracted_at": row["extracted_at"] or "",
        }

    def upsert_attachment(self, record: dict[str, Any]) -> None:
        values = {
            "voucher_id": record["voucher_id"],
            "attachment_no": str(record["attachment_no"]),
            "sha256_hash": record["sha256_hash"],
            "voucher_no": record.get("voucher_no", ""),
            "original_filename": record.get("original_filename", ""),
            "saved_filename": record.get("saved_filename", ""),
            "local_path": record.get("local_path", ""),
            "file_extension": record.get("file_extension", ""),
            "file_size_bytes": int(record.get("file_size_bytes", 0)),
            "uploaded_on": record.get("uploaded_on", ""),
            "uploaded_by": record.get("uploaded_by", ""),
            "extracted_text": record.get("extracted_text", ""),
            "ocr_used": 1 if record.get("ocr_used") else 0,
            "gemini_json": json.dumps(record["gemini_data"], ensure_ascii=False)
            if record.get("gemini_data") is not None
            else None,
            "gemini_model": record.get("gemini_model", ""),
            "extraction_error": record.get("extraction_error", ""),
            "extracted_at": record.get("extracted_at") or utc_now_iso(),
            "is_demo": 1 if record.get("is_demo") else 0,
        }
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(attachments_tbl.c.voucher_id).where(
                    and_(
                        attachments_tbl.c.voucher_id == values["voucher_id"],
                        attachments_tbl.c.attachment_no == values["attachment_no"],
                        attachments_tbl.c.sha256_hash == values["sha256_hash"],
                    )
                )
            ).first()
            if existing is None:
                conn.execute(attachments_tbl.insert().values(**values))
            else:
                conn.execute(
                    attachments_tbl.update()
                    .where(
                        and_(
                            attachments_tbl.c.voucher_id == values["voucher_id"],
                            attachments_tbl.c.attachment_no == values["attachment_no"],
                            attachments_tbl.c.sha256_hash == values["sha256_hash"],
                        )
                    )
                    .values(**values)
                )

    def save_line_item_result(
        self,
        run_id: str,
        change_reason: str,
        item_data: dict[str, Any],
    ) -> None:
        now_iso = utc_now_iso()
        att_hashes_json = json.dumps(sorted(item_data.get("attachment_hashes", [])))
        issues_json = json.dumps(item_data.get("detected_issues", []), ensure_ascii=False)
        uncertainties_json = json.dumps(item_data.get("uncertainties", []), ensure_ascii=False)
        validations_json = json.dumps(item_data.get("validation_results", {}), ensure_ascii=False)

        line_no = int(item_data["line_no"])
        voucher_id = item_data["voucher_id"]

        values = {
            "voucher_id": voucher_id,
            "line_no": line_no,
            "voucher_no": item_data.get("voucher_no", ""),
            "employee_id": item_data.get("employee_id", ""),
            "employee_name": item_data.get("employee_name", ""),
            "project_name": item_data.get("project_name", ""),
            "voucher_date": item_data.get("voucher_date", ""),
            "submission_date": item_data.get("submission_date", ""),
            "line_date": item_data.get("line_date", ""),
            "expense_group": item_data.get("expense_group", ""),
            "expense_subgroup": item_data.get("expense_subgroup", ""),
            "amt_before_gst": float(item_data.get("amt_before_gst", 0.0)),
            "cgst_per": float(item_data.get("cgst_per", 0.0)),
            "sgst_per": float(item_data.get("sgst_per", 0.0)),
            "igst_per": float(item_data.get("igst_per", 0.0)),
            "cgst_amt": float(item_data.get("cgst_amt", 0.0)),
            "sgst_amt": float(item_data.get("sgst_amt", 0.0)),
            "igst_amt": float(item_data.get("igst_amt", 0.0)),
            "amount_including_tax": float(item_data.get("amount_including_tax", 0.0)),
            "voucher_total_amount": float(
                item_data.get("voucher_total_amount", item_data.get("amount_including_tax", 0.0))
            ),
            "payment_status": item_data.get("payment_status", ""),
            "erp_workflow_status": item_data.get("erp_workflow_status", ""),
            "remarks": item_data.get("remarks", ""),
            "supporting_doc_submitted": item_data.get("supporting_doc_submitted", ""),
            "erp_updated_on": item_data.get("erp_updated_on", ""),
            "supporting_docs_url": item_data.get("supporting_docs_url", ""),
            "voucher_url": item_data.get("voucher_url", ""),
            "voucher_kind": item_data.get("voucher_kind") or "Cash Payment",
            "tour_json": json.dumps(item_data["tour"], ensure_ascii=False, default=str) if item_data.get("tour") else "",
            "source_hash": item_data.get("source_hash", ""),
            "attachment_hashes_json": att_hashes_json,
            "policy_version": item_data.get("policy_version", ""),
            "processing_status": item_data.get("processing_status", "COMPLETED"),
            "last_decision": item_data.get("last_decision", "SUSPECT"),
            "decision_reason": item_data.get("decision_reason", ""),
            "detected_issues_json": issues_json,
            "uncertainties_json": uncertainties_json,
            "required_action": item_data.get("required_action", ""),
            "validation_results_json": validations_json,
            "gemini_analysis_ref": item_data.get("gemini_analysis_ref", ""),
            "error_message": item_data.get("error_message", ""),
            "last_processed_at": now_iso,
            "is_demo": 1 if item_data.get("is_demo") else 0,
        }

        with self.engine.begin() as conn:
            existing = conn.execute(
                select(
                    voucher_line_items_tbl.c.reviewer_decision,
                    voucher_line_items_tbl.c.reviewer_name,
                    voucher_line_items_tbl.c.reviewer_remarks,
                    voucher_line_items_tbl.c.review_date,
                ).where(
                    and_(
                        voucher_line_items_tbl.c.voucher_id == voucher_id,
                        voucher_line_items_tbl.c.line_no == line_no,
                    )
                )
            ).mappings().first()

            if existing is None:
                values.update(
                    {
                        "reviewer_decision": item_data.get("reviewer_decision", ""),
                        "reviewer_name": item_data.get("reviewer_name", ""),
                        "reviewer_remarks": item_data.get("reviewer_remarks", ""),
                        "review_date": item_data.get("review_date", ""),
                    }
                )
                conn.execute(voucher_line_items_tbl.insert().values(**values))
            else:
                # Preserve existing human review unless explicitly overwritten
                values.update(
                    {
                        "reviewer_decision": item_data.get("reviewer_decision") or existing["reviewer_decision"] or "",
                        "reviewer_name": item_data.get("reviewer_name") or existing["reviewer_name"] or "",
                        "reviewer_remarks": item_data.get("reviewer_remarks") or existing["reviewer_remarks"] or "",
                        "review_date": item_data.get("review_date") or existing["review_date"] or "",
                    }
                )
                conn.execute(
                    voucher_line_items_tbl.update()
                    .where(
                        and_(
                            voucher_line_items_tbl.c.voucher_id == voucher_id,
                            voucher_line_items_tbl.c.line_no == line_no,
                        )
                    )
                    .values(**values)
                )

            conn.execute(
                processing_history_tbl.insert().values(
                    run_id=run_id,
                    voucher_id=voucher_id,
                    line_no=line_no,
                    voucher_no=item_data.get("voucher_no", ""),
                    change_reason=change_reason,
                    source_hash=item_data.get("source_hash", ""),
                    attachment_hashes_json=att_hashes_json,
                    policy_version=item_data.get("policy_version", ""),
                    gemini_model=item_data.get("gemini_model", ""),
                    validation_results_json=validations_json,
                    final_decision=item_data.get("last_decision", "SUSPECT"),
                    decision_reason=item_data.get("decision_reason", ""),
                    detected_issues_json=issues_json,
                    uncertainties_json=uncertainties_json,
                    required_action=item_data.get("required_action", ""),
                    processing_status=item_data.get("processing_status", "COMPLETED"),
                    error_message=item_data.get("error_message", ""),
                    processed_at=now_iso,
                )
            )

    def save_human_review(
        self,
        voucher_id: str,
        line_no: int,
        reviewer_decision: str,
        reviewer_name: str,
        reviewer_remarks: str,
    ) -> bool:
        """Persist Accounts human review decision & remarks and append audit entry."""
        review_ts = utc_now_iso()
        with self.engine.begin() as conn:
            row = conn.execute(
                select(voucher_line_items_tbl).where(
                    and_(
                        voucher_line_items_tbl.c.voucher_id == voucher_id,
                        voucher_line_items_tbl.c.line_no == line_no,
                    )
                )
            ).mappings().first()
            if row is None:
                return False

            conn.execute(
                voucher_line_items_tbl.update()
                .where(
                    and_(
                        voucher_line_items_tbl.c.voucher_id == voucher_id,
                        voucher_line_items_tbl.c.line_no == line_no,
                    )
                )
                .values(
                    reviewer_decision=reviewer_decision.strip(),
                    reviewer_name=reviewer_name.strip(),
                    reviewer_remarks=reviewer_remarks.strip(),
                    review_date=review_ts,
                )
            )

            conn.execute(
                processing_history_tbl.insert().values(
                    run_id="human-review",
                    voucher_id=voucher_id,
                    line_no=line_no,
                    voucher_no=row["voucher_no"],
                    change_reason="accounts_manual_review",
                    source_hash=row["source_hash"],
                    attachment_hashes_json=row["attachment_hashes_json"],
                    policy_version=row["policy_version"],
                    gemini_model="",
                    validation_results_json=row["validation_results_json"],
                    final_decision=row["last_decision"],
                    decision_reason=f"Human Review ({reviewer_decision}) by {reviewer_name}: {reviewer_remarks}",
                    detected_issues_json=row["detected_issues_json"],
                    uncertainties_json=row["uncertainties_json"],
                    required_action=row["required_action"],
                    processing_status="REVIEWED",
                    error_message="",
                    processed_at=review_ts,
                )
            )
            return True

    def get_history_for_voucher(self, voucher_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(processing_history_tbl)
                .where(processing_history_tbl.c.voucher_id == voucher_id)
                .order_by(processing_history_tbl.c.history_id.asc())
            ).mappings().all()
        return [dict(r) for r in rows]

    def get_known_historical_claims(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            stmt = select(
                attachments_tbl.c.voucher_id,
                attachments_tbl.c.voucher_no,
                attachments_tbl.c.attachment_no,
                attachments_tbl.c.sha256_hash,
                attachments_tbl.c.original_filename,
                attachments_tbl.c.gemini_json,
                voucher_line_items_tbl.c.employee_id,
                voucher_line_items_tbl.c.employee_name,
                voucher_line_items_tbl.c.amount_including_tax,
                voucher_line_items_tbl.c.voucher_date,
            ).select_from(
                attachments_tbl.outerjoin(
                    voucher_line_items_tbl,
                    attachments_tbl.c.voucher_id == voucher_line_items_tbl.c.voucher_id,
                )
            )
            rows = conn.execute(stmt).mappings().all()
        results: list[dict[str, Any]] = []
        for r in rows:
            entry = dict(r)
            entry["gemini_data"] = json.loads(r["gemini_json"]) if r["gemini_json"] else {}
            results.append(entry)
        return results

    def count_line_items(self) -> int:
        with self.engine.connect() as conn:
            val = conn.execute(select(func.count()).select_from(voucher_line_items_tbl)).scalar()
        return int(val or 0)

    def list_line_items(
        self,
        decision: str | None = None,
        review_status: str | None = None,
        search: str | None = None,
        expense_group: str | None = None,
    ) -> list[dict[str, Any]]:
        stmt = select(voucher_line_items_tbl)
        conditions = []
        if decision and decision.upper() != "ALL":
            conditions.append(voucher_line_items_tbl.c.last_decision == decision.upper())
        if expense_group and expense_group.upper() != "ALL":
            conditions.append(voucher_line_items_tbl.c.expense_group == expense_group)
        if review_status == "PENDING":
            conditions.append(
                or_(
                    voucher_line_items_tbl.c.reviewer_decision.is_(None),
                    voucher_line_items_tbl.c.reviewer_decision == "",
                )
            )
        elif review_status == "REVIEWED":
            conditions.append(
                and_(
                    voucher_line_items_tbl.c.reviewer_decision.is_not(None),
                    voucher_line_items_tbl.c.reviewer_decision != "",
                )
            )
        if search:
            pat = f"%{search.strip()}%"
            conditions.append(
                or_(
                    voucher_line_items_tbl.c.voucher_no.ilike(pat),
                    voucher_line_items_tbl.c.employee_name.ilike(pat),
                    voucher_line_items_tbl.c.project_name.ilike(pat),
                    voucher_line_items_tbl.c.expense_group.ilike(pat),
                    voucher_line_items_tbl.c.expense_subgroup.ilike(pat),
                )
            )
        if conditions:
            stmt = stmt.where(and_(*conditions))

        stmt = stmt.order_by(
            voucher_line_items_tbl.c.last_processed_at.desc(),
            voucher_line_items_tbl.c.voucher_no.asc(),
            voucher_line_items_tbl.c.line_no.asc(),
        )
        with self.engine.connect() as conn:
            rows = conn.execute(stmt).mappings().all()
            att_counts = conn.execute(
                select(attachments_tbl.c.voucher_id, func.count().label("cnt"))
                .group_by(attachments_tbl.c.voucher_id)
            ).mappings().all()
        count_map = {r["voucher_id"]: int(r["cnt"]) for r in att_counts}

        items: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["detected_issues"] = json.loads(d.get("detected_issues_json") or "[]")
            d["uncertainties"] = json.loads(d.get("uncertainties_json") or "[]")
            d["validation_results"] = json.loads(d.get("validation_results_json") or "{}")
            d["attachment_count"] = count_map.get(d["voucher_id"], 0)
            d["is_demo"] = bool(d.get("is_demo"))
            items.append(d)
        return items

    def get_voucher_line_detail(self, voucher_id: str, line_no: int) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(voucher_line_items_tbl).where(
                    and_(
                        voucher_line_items_tbl.c.voucher_id == voucher_id,
                        voucher_line_items_tbl.c.line_no == line_no,
                    )
                )
            ).mappings().first()
            if row is None:
                return None

            siblings = conn.execute(
                select(
                    voucher_line_items_tbl.c.line_no,
                    voucher_line_items_tbl.c.expense_group,
                    voucher_line_items_tbl.c.expense_subgroup,
                    voucher_line_items_tbl.c.amount_including_tax,
                    voucher_line_items_tbl.c.last_decision,
                )
                .where(voucher_line_items_tbl.c.voucher_id == voucher_id)
                .order_by(voucher_line_items_tbl.c.line_no.asc())
            ).mappings().all()

            atts = conn.execute(
                select(attachments_tbl).where(attachments_tbl.c.voucher_id == voucher_id)
            ).mappings().all()

            history = conn.execute(
                select(processing_history_tbl)
                .where(
                    and_(
                        processing_history_tbl.c.voucher_id == voucher_id,
                        processing_history_tbl.c.line_no == line_no,
                    )
                )
                .order_by(processing_history_tbl.c.history_id.desc())
            ).mappings().all()

        detail = dict(row)
        detail["detected_issues"] = json.loads(detail.get("detected_issues_json") or "[]")
        detail["uncertainties"] = json.loads(detail.get("uncertainties_json") or "[]")
        detail["validation_results"] = json.loads(detail.get("validation_results_json") or "{}")
        detail["is_demo"] = bool(detail.get("is_demo"))
        detail["sibling_lines"] = [dict(s) for s in siblings]
        detail["attachments"] = [
            {
                **dict(a),
                "gemini_data": json.loads(a["gemini_json"]) if a.get("gemini_json") else {},
                "is_demo": bool(a.get("is_demo")),
            }
            for a in atts
        ]
        detail["history"] = [dict(h) for h in history]
        return detail

    def get_attachments_for_voucher(self, voucher_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(attachments_tbl).where(attachments_tbl.c.voucher_id == voucher_id)
            ).mappings().all()
        return [
            {
                **dict(r),
                "gemini_data": json.loads(r["gemini_json"]) if r.get("gemini_json") else {},
            }
            for r in rows
        ]

    def get_attachment_by_no(self, voucher_id: str, attachment_no: str) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(attachments_tbl).where(
                    and_(
                        attachments_tbl.c.voucher_id == voucher_id,
                        attachments_tbl.c.attachment_no == str(attachment_no),
                    )
                )
            ).mappings().first()
        return dict(row) if row else None

    def get_dashboard_summary(self) -> dict[str, Any]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(
                    voucher_line_items_tbl.c.voucher_id,
                    voucher_line_items_tbl.c.last_decision,
                    voucher_line_items_tbl.c.reviewer_decision,
                    voucher_line_items_tbl.c.amount_including_tax,
                    voucher_line_items_tbl.c.processing_status,
                    voucher_line_items_tbl.c.is_demo,
                )
            ).mappings().all()
            recent_runs = conn.execute(
                select(runs_tbl).order_by(runs_tbl.c.started_at.desc()).limit(5)
            ).mappings().all()

        unique_vouchers = {r["voucher_id"] for r in rows}
        approve = sum(1 for r in rows if r["last_decision"] == "APPROVE")
        disapprove = sum(1 for r in rows if r["last_decision"] == "DISAPPROVE")
        suspect = sum(1 for r in rows if r["last_decision"] == "SUSPECT")
        reviewed = sum(1 for r in rows if (r["reviewer_decision"] or "").strip() != "")
        errors = sum(1 for r in rows if r["processing_status"] == "ERROR")
        total_amount = round(sum(float(r["amount_including_tax"] or 0.0) for r in rows), 2)
        demo_count = sum(1 for r in rows if r["is_demo"])

        return {
            "unique_vouchers": len(unique_vouchers),
            "total_line_items": len(rows),
            "approve_count": approve,
            "disapprove_count": disapprove,
            "suspect_count": suspect,
            "reviewed_count": reviewed,
            "pending_review_count": len(rows) - reviewed,
            "technical_error_count": errors,
            "total_claimed_amount": total_amount,
            "demo_line_items": demo_count,
            "recent_runs": [dict(r) for r in recent_runs],
        }

    def clear_demo_records(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(attachments_tbl).where(attachments_tbl.c.is_demo == 1))
            conn.execute(delete(voucher_line_items_tbl).where(voucher_line_items_tbl.c.is_demo == 1))

    def export_all_rows_for_report(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self.engine.connect() as conn:
            line_rows = conn.execute(
                select(voucher_line_items_tbl).order_by(
                    voucher_line_items_tbl.c.voucher_date.desc(),
                    voucher_line_items_tbl.c.voucher_no.asc(),
                    voucher_line_items_tbl.c.line_no.asc(),
                )
            ).mappings().all()
            att_rows = conn.execute(
                select(attachments_tbl).order_by(
                    attachments_tbl.c.voucher_no.asc(),
                    attachments_tbl.c.attachment_no.asc(),
                )
            ).mappings().all()
        return [dict(r) for r in line_rows], [dict(a) for a in att_rows]

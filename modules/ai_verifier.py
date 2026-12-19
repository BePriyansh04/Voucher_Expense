"""Orchestrate document reading, OCR, caching, and Gemini structured extraction."""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from config import AppConfig
from database.database import VoucherDatabase
from erp.fetch_attachments import DownloadedAttachment
from modules.document_reader import read_supporting_document
from modules.gemini_client import QUOTA_PREFIX, ExtractedDocumentSchema, GeminiDocumentClient

logger = logging.getLogger(__name__)


@dataclass
class AnalyzedAttachment:
    """Combined attachment metadata, extracted text, and Gemini structured JSON."""

    attachment_no: str
    original_filename: str
    local_path: str
    file_extension: str
    sha256_hash: str
    is_supported: bool
    is_readable: bool
    extracted_text: str = ""
    ocr_used: bool = False
    gemini_status: str = ""
    gemini_model: str = ""
    gemini_data: dict[str, Any] = field(default_factory=dict)
    error_message: str = ""


@dataclass
class VoucherEvidenceBundle:
    """Aggregated document evidence across all attachments for one voucher."""

    voucher_id: str
    voucher_no: str
    attachments: list[AnalyzedAttachment] = field(default_factory=list)
    technical_errors: list[str] = field(default_factory=list)
    gemini_reference_path: str = ""
    ai_read_count: int = 0
    quota_exhausted: bool = False


def build_voucher_context(lines: list[Any], rules: Any) -> str:
    """Describe the voucher and its Annexure 1 requirements for the Gemini prompt.

    `lines` are NormalizedVoucherLine objects, `rules` is ExpenseRules. Typed loosely
    to avoid an import cycle with voucher_validator.
    """
    from modules.master_rules import requirement_components
    from modules.voucher_validator import _lookup_supporting_requirement

    if not lines:
        return ""
    head = lines[0]
    out = [
        f"Voucher: {head.voucher_no} dated {head.voucher_date}; employee {head.employee_name}; "
        f"project {head.project_name}; voucher total INR {head.voucher_total_amount:,.2f}.",
        "Bill-to company should be Desire Energy Solutions Pvt. Ltd.",
    ]
    tour = getattr(head, "tour", None) or {}
    if tour:
        out.append(
            f"This is a TOUR EXPENSE voucher ({tour.get('tour_voucher_type') or 'type not set'}) for a "
            f"{tour.get('designation') or 'employee'}; tour {tour.get('from_date')} to {tour.get('to_date')}. "
            "Under the TA/DA policy, payment proof is mandatory for every bill; a personal vehicle claim "
            "needs prior written HOD approval; DA needs no bill. "
        )
        # The check points approve several lines on any ONE of the documents
        # they name, which contradicts the blanket "payment proof for every
        # bill" above. Left unsaid, the model reports a missing payment proof
        # beside a ticket that already settles the claim.
        out.append(
            "Tour check points, which override the line above where they differ: a bus or train journey is "
            "settled by the TICKET or by UPI, either one alone; an auto or an online cab or bike booking by a "
            "CASH VOUCHER or UPI or the booking invoice; food by a CASH VOUCHER (day-wise) or a food bill; "
            "other tour expenses by a TOLL STATEMENT or UPI; a company vehicle by a PETROL SLIP or UPI; and DA "
            "by nothing at all. Where one of these is attached, do not report the others as missing. "
            "Where an invoice and a UPI screenshot show the SAME amount they are one payment, not two."
        )
        from modules.tada_rules import supporting_waiver

        waived, why = supporting_waiver(tour.get("voucher_category"),
                                        tour.get("from_place"), tour.get("to_place"),
                                        tour.get("tour_voucher_type"))
        if waived:
            # Without this the model hunts for a bill that does not exist and
            # reports its absence, which then reads as a finding.
            out.append(
                f"{why} Do NOT report a missing bill, ticket or payment proof for this line: "
                "none is required. Judge only what is actually attached."
            )
        out.append(
            "Note: A single tour expense line (e.g. Food Expenses, Lodging, Travel) can have MULTIPLE "
            "supporting bills/receipts from DIFFERENT restaurants or vendors whose amounts add up to the claimed "
            "line amount, plus separate payment proofs. Treat each valid bill/receipt/payment proof as Relevant "
            "even if its amount is only part of the line total."
        )
    for ln in lines:
        req = _lookup_supporting_requirement(rules, ln.expense_group, ln.expense_subgroup)
        comps = requirement_components(req, ln.amount_including_tax)
        out.append(
            f"Line {ln.line_no}: {ln.expense_group} / {ln.expense_subgroup}, dated {ln.line_date}, "
            f"INR {ln.amount_including_tax:,.2f}"
            + (f", remarks: {ln.remarks}" if getattr(ln, "remarks", "") else "")
        )
        if comps:
            out.append("  REQUIRED SUPPORTING DOCUMENTS: " + " | ".join(f'"{c}"' for c in comps))
        if req is not None and req.additional_instructions:
            # The exception is not background reading: it says what may be
            # approved when the main document is not there, and a model that
            # treats it as a note still reports the main document missing.
            out.append(f"  Policy note (EXCEPTIONS APPLY): {req.additional_instructions}")
            out.append(
                "  If an exception above covers what is attached, treat the requirement as met and do not "
                "report the document it excuses as missing."
            )
    return "\n".join(out)


def _context_key(voucher_context: str, model: str) -> str:
    return hashlib.sha256(f"{model}\n{voucher_context}".encode("utf-8")).hexdigest()[:16]


@dataclass
class PreparedDocuments:
    """A voucher's documents with their Gemini reads already in flight.

    Produced by `prepare_voucher_documents`, consumed by `assemble_evidence`.
    Splitting the two lets the next voucher's Gemini calls run while this one is
    still waiting its turn for the (ordered) policy decision.
    """

    voucher_id: str
    voucher_no: str
    ctx_key: str
    items: list[tuple[DownloadedAttachment, dict[str, Any] | None, Any]]
    futures: dict[int, Future]


def prepare_voucher_documents(
    cfg: AppConfig,
    db: VoucherDatabase,
    voucher_id: str,
    voucher_no: str,
    downloaded_attachments: list[DownloadedAttachment],
    client: GeminiDocumentClient,
    pool: ThreadPoolExecutor,
    voucher_context: str = "",
    progress: Callable[[str], None] | None = None,
) -> PreparedDocuments:
    """Cache lookup + local read, then submit one Gemini call per document to `pool`.

    Returns immediately; nothing here waits for Gemini.
    """
    emit = progress or (lambda _m: None)
    ctx_key = _context_key(voucher_context, cfg.gemini.model)
    # A read made for the same voucher context by ANY configured model is valid
    # evidence: switching the primary model must not re-read every document.
    accepted_keys = {
        _context_key(voucher_context, m) for m in (cfg.gemini.model, *cfg.gemini.fallback_models)
    }
    items: list[tuple[DownloadedAttachment, dict[str, Any] | None, Any]] = []
    for att in downloaded_attachments:
        cached = db.get_cached_attachment_analysis(
            voucher_id=voucher_id,
            attachment_no=att.attachment_no,
            sha256_hash=att.sha256_hash,
        )
        if cached and cached.get("gemini_data") and cached["gemini_data"].get("_context_key") in accepted_keys:
            items.append((att, cached, None))
        else:
            doc = read_supporting_document(Path(att.local_path), original_filename=att.original_filename)
            items.append((att, None, doc))

    futures: dict[int, Future] = {}
    for i, (_att, cached, doc) in enumerate(items):
        if cached is None and doc.is_supported and doc.is_readable:
            futures[i] = pool.submit(client.analyze_document, doc, voucher_context=voucher_context)
    if futures and cfg.gemini.enabled:
        emit(f"    {voucher_no or voucher_id}: Gemini reading {len(futures)} supporting document(s)...")
    return PreparedDocuments(voucher_id, voucher_no, ctx_key, items, futures)


def analyze_voucher_attachments(
    cfg: AppConfig,
    db: VoucherDatabase,
    voucher_id: str,
    voucher_no: str,
    downloaded_attachments: list[DownloadedAttachment],
    gemini_client: GeminiDocumentClient | None = None,
    voucher_context: str = "",
    progress: Callable[[str], None] | None = None,
    prepared: PreparedDocuments | None = None,
) -> VoucherEvidenceBundle:
    """Read, OCR, and extract structured Gemini JSON for all attachments of a voucher.

    A cached Gemini result is reused only if it was produced for the same voucher
    context and model; otherwise the requirement ticks it carries could be stale.

    Pass `prepared` (from `prepare_voucher_documents`) when the Gemini reads were
    started earlier on a shared pool; otherwise they are started and awaited here.
    """
    client = gemini_client or GeminiDocumentClient(cfg.gemini)
    emit = progress or (lambda _m: None)
    if prepared is None:
        workers = max(1, cfg.gemini.max_concurrency)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gemini") as pool:
            prepared = prepare_voucher_documents(
                cfg, db, voucher_id, voucher_no, downloaded_attachments, client, pool,
                voucher_context=voucher_context, progress=progress,
            )
            return assemble_evidence(cfg, db, prepared, emit)
    return assemble_evidence(cfg, db, prepared, emit)


def assemble_evidence(
    cfg: AppConfig,
    db: VoucherDatabase,
    prepared: PreparedDocuments,
    emit: Callable[[str], None],
) -> VoucherEvidenceBundle:
    """Wait for this voucher's Gemini reads, save each attachment, build the evidence bundle."""
    voucher_id, voucher_no, ctx_key = prepared.voucher_id, prepared.voucher_no, prepared.ctx_key
    bundle = VoucherEvidenceBundle(voucher_id=voucher_id, voucher_no=voucher_no)
    serialized_records: list[dict[str, Any]] = []
    gemini_results = {i: fut.result() for i, fut in prepared.futures.items()}
    prepared_items = prepared.items

    # Assemble evidence in the original attachment order.
    for idx, (att, cached, doc) in enumerate(prepared_items):
        if cached is not None:
            analyzed = AnalyzedAttachment(
                attachment_no=att.attachment_no,
                original_filename=att.original_filename,
                local_path=att.local_path,
                file_extension=att.file_extension,
                sha256_hash=att.sha256_hash,
                is_supported=True,
                is_readable=True,
                extracted_text=cached["extracted_text"],
                ocr_used=cached["ocr_used"],
                gemini_status="CACHED",
                gemini_model=cached["gemini_model"],
                gemini_data=cached["gemini_data"],
                error_message=cached["extraction_error"],
            )
            bundle.ai_read_count += 1
            bundle.attachments.append(analyzed)
            serialized_records.append(analyzed.__dict__)
            continue

        if not doc.is_supported or not doc.is_readable:
            err = doc.error_message or "Unreadable or unsupported attachment."
            analyzed = AnalyzedAttachment(
                attachment_no=att.attachment_no,
                original_filename=att.original_filename,
                local_path=att.local_path,
                file_extension=att.file_extension,
                sha256_hash=att.sha256_hash,
                is_supported=doc.is_supported,
                is_readable=doc.is_readable,
                extracted_text=doc.extracted_text,
                ocr_used=doc.ocr_used,
                gemini_status="SKIPPED",
                gemini_model=cfg.gemini.model,
                error_message=err,
            )
            bundle.technical_errors.append(f"{att.original_filename}: {err}")
            db.upsert_attachment(
                {
                    "voucher_id": voucher_id,
                    "attachment_no": att.attachment_no,
                    "sha256_hash": att.sha256_hash,
                    "voucher_no": voucher_no,
                    "original_filename": att.original_filename,
                    "saved_filename": att.saved_filename,
                    "local_path": att.local_path,
                    "file_extension": att.file_extension,
                    "file_size_bytes": att.file_size_bytes,
                    "uploaded_on": att.uploaded_on,
                    "uploaded_by": att.uploaded_by,
                    "extracted_text": doc.extracted_text,
                    "ocr_used": doc.ocr_used,
                    "gemini_data": None,
                    "gemini_model": cfg.gemini.model,
                    "extraction_error": err,
                }
            )
            bundle.attachments.append(analyzed)
            serialized_records.append(analyzed.__dict__)
            continue

        gemini_res = gemini_results[idx]
        if gemini_res.status == "ERROR" and gemini_res.error_message.startswith(QUOTA_PREFIX):
            if not bundle.quota_exhausted:
                emit(f"    {gemini_res.error_message}")
            bundle.quota_exhausted = True
        gemini_dict: dict[str, Any] = {}
        err_msg = gemini_res.error_message

        if gemini_res.status == "SUCCESS" and gemini_res.data is not None:
            gemini_dict = gemini_res.data.model_dump()
            gemini_dict["_context_key"] = ctx_key
            bundle.ai_read_count += 1
        elif gemini_res.status == "DISABLED":
            # Build minimal placeholder structure without calling external API
            placeholder = ExtractedDocumentSchema(
                document_type="Pending Gemini Extraction",
                readability="Clear" if doc.extracted_text else "Partially Readable",
                missing_fields=[],
                uncertainties=["Gemini API disabled by configuration; OCR/text only."],
                extraction_confidence=0.0,
            )
            gemini_dict = placeholder.model_dump()
        else:
            bundle.technical_errors.append(f"{att.original_filename}: {err_msg}")

        db.upsert_attachment(
            {
                "voucher_id": voucher_id,
                "attachment_no": att.attachment_no,
                "sha256_hash": att.sha256_hash,
                "voucher_no": voucher_no,
                "original_filename": att.original_filename,
                "saved_filename": att.saved_filename,
                "local_path": att.local_path,
                "file_extension": att.file_extension,
                "file_size_bytes": att.file_size_bytes,
                "uploaded_on": att.uploaded_on,
                "uploaded_by": att.uploaded_by,
                "extracted_text": doc.extracted_text,
                "ocr_used": doc.ocr_used,
                "gemini_data": gemini_dict if gemini_res.status == "SUCCESS" else None,
                "gemini_model": gemini_res.model,
                "extraction_error": err_msg,
            }
        )

        analyzed = AnalyzedAttachment(
            attachment_no=att.attachment_no,
            original_filename=att.original_filename,
            local_path=att.local_path,
            file_extension=att.file_extension,
            sha256_hash=att.sha256_hash,
            is_supported=doc.is_supported,
            is_readable=doc.is_readable,
            extracted_text=doc.extracted_text,
            ocr_used=doc.ocr_used,
            gemini_status=gemini_res.status,
            gemini_model=gemini_res.model,
            gemini_data=gemini_dict,
            error_message=err_msg,
        )
        bundle.attachments.append(analyzed)
        serialized_records.append(analyzed.__dict__)

    if serialized_records:
        safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (voucher_no or voucher_id))
        ref_path = cfg.paths.extracted_data_dir / f"{safe_name}_{voucher_id}_extracted.json"
        ref_path.write_text(json.dumps(serialized_records, indent=2, ensure_ascii=False), encoding="utf-8")
        bundle.gemini_reference_path = str(ref_path)

    return bundle

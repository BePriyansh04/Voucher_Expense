"""Normalize Desire iERP voucher records and line items for downstream validation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


from database.database import compute_dict_hash
from erp.fetch_vouchers import VoucherRecord


@dataclass
class NormalizedVoucherLine:
    """Flat, auditable representation of a single voucher expense line item."""

    voucher_id: str
    line_no: int
    voucher_no: str
    employee_id: str
    employee_name: str
    project_name: str
    voucher_date: str
    submission_date: str
    line_date: str
    expense_group: str
    expense_subgroup: str
    amt_before_gst: float
    cgst_per: float
    sgst_per: float
    igst_per: float
    cgst_amt: float
    sgst_amt: float
    igst_amt: float
    amount_including_tax: float
    voucher_total_amount: float
    payment_status: str
    erp_workflow_status: str
    remarks: str
    supporting_doc_submitted: str
    erp_updated_on: str
    approval_emails_or_notes: str = ""
    employee_team: str = ""
    # Deep links back into Desire iERP so the Excel report is clickable.
    supporting_docs_url: str = ""
    voucher_url: str = ""
    source_hash: str = ""
    # "Cash Payment" or "Tour Expense". Tour lines also carry the TA/DA context
    # (designation, city type, times, km, per-day totals) the policy check needs.
    voucher_kind: str = "Cash Payment"
    tour: dict[str, Any] = field(default_factory=dict)

    def compute_source_hash(self) -> str:
        payload = asdict(self)
        payload.pop("source_hash", None)
        # URLs are navigation metadata, not voucher content. Excluding them keeps the
        # incremental hash stable so a changed base URL does not reprocess everything.
        payload.pop("supporting_docs_url", None)
        payload.pop("voucher_url", None)
        # Cash lines hash exactly as before the tour fields existed, so adding tour
        # support does not make every cash line look changed.
        if payload.get("voucher_kind") == "Cash Payment" and not payload.get("tour"):
            payload.pop("voucher_kind", None)
            payload.pop("tour", None)
        return compute_dict_hash(payload)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_float(val: Any) -> float:
    # `val != val` is true only for NaN, which is what pandas' isna() means for
    # a float. Written out so this module does not drag pandas in: pandas costs
    # 50 MB of resident memory, and a live run - which never reads an Excel
    # export - would spend that for nothing on a 512 MB server.
    if val is None or (isinstance(val, float) and val != val):
        return 0.0
    text = str(val).replace(",", "").replace("₹", "").strip()
    if not text:
        return 0.0
    try:
        return float(Decimal(text))
    except InvalidOperation:
        return 0.0


def _infer_workflow_and_payment_status(record: VoucherRecord) -> tuple[str, str, str]:
    """Extract distinct ERP workflow status and payment status from Voucher Details."""
    erp_workflow_status = ""
    payment_status = ""
    erp_updated_on = ""

    if record.workflow_history:
        latest = record.workflow_history[-1]
        erp_workflow_status = latest.approved_disapproved or latest.action
        erp_updated_on = latest.updated_on or latest.approved_disapproved_on or latest.inserted_on
        for entry in reversed(record.workflow_history):
            if "pay" in entry.action.lower() or "paid" in entry.approved_disapproved.lower():
                payment_status = entry.approved_disapproved or entry.action
                break

    if not payment_status:
        payment_status = "Pending / Unknown"
    if not erp_workflow_status:
        erp_workflow_status = "Open"

    return payment_status, erp_workflow_status, erp_updated_on


def normalize_voucher_record(record: VoucherRecord) -> list[NormalizedVoucherLine]:
    """Expand one VoucherRecord into row-level NormalizedVoucherLine items."""
    payment_status, erp_workflow_status, erp_updated_on = _infer_workflow_and_payment_status(record)
    approval_notes = " | ".join(
        f"{k}: {v}" for k, v in record.disapproved_details.items() if v
    )

    lines: list[NormalizedVoucherLine] = []
    if not record.line_items:
        fallback = NormalizedVoucherLine(
            voucher_id=record.voucher_id,
            line_no=0,
            voucher_no=record.voucher_no,
            employee_id=record.employee_id,
            employee_name=record.employee_name,
            project_name=record.project_name,
            voucher_date=record.voucher_date,
            submission_date=record.submission_date,
            line_date=record.voucher_date,
            expense_group=record.expense_group,
            expense_subgroup="",
            amt_before_gst=record.total_amount,
            cgst_per=0.0,
            sgst_per=0.0,
            igst_per=0.0,
            cgst_amt=0.0,
            sgst_amt=0.0,
            igst_amt=0.0,
            amount_including_tax=record.total_amount,
            voucher_total_amount=record.total_amount,
            payment_status=payment_status,
            erp_workflow_status=erp_workflow_status,
            remarks="",
            supporting_doc_submitted="",
            erp_updated_on=erp_updated_on,
            approval_emails_or_notes=approval_notes,
            supporting_docs_url=record.view_upload_files_url,
            voucher_url=record.source_url,
        )
        fallback.source_hash = fallback.compute_source_hash()
        return [fallback]

    voucher_total = record.total_amount or sum(li.amount for li in record.line_items)
    for item in record.line_items:
        base_amt = item.amt_before_gst
        cgst_per = round((item.cgst_amt if hasattr(item, "cgst_amt") else item.cgst_amount) / base_amt * 100, 2) if base_amt else 0.0
        sgst_per = round(item.sgst_amount / base_amt * 100, 2) if base_amt else 0.0
        igst_per = round(item.igst_amount / base_amt * 100, 2) if base_amt else 0.0

        norm = NormalizedVoucherLine(
            voucher_id=record.voucher_id,
            line_no=item.line_no,
            voucher_no=record.voucher_no,
            employee_id=record.employee_id,
            employee_name=record.employee_name,
            project_name=record.project_name,
            voucher_date=record.voucher_date,
            submission_date=record.submission_date,
            line_date=item.line_date or record.voucher_date,
            expense_group=item.expense_group or record.expense_group,
            expense_subgroup=item.expense_subgroup,
            amt_before_gst=item.amt_before_gst,
            cgst_per=cgst_per,
            sgst_per=sgst_per,
            igst_per=igst_per,
            cgst_amt=item.cgst_amount,
            sgst_amt=item.sgst_amount,
            igst_amt=item.igst_amount,
            amount_including_tax=item.amount,
            voucher_total_amount=voucher_total,
            payment_status=payment_status,
            erp_workflow_status=erp_workflow_status,
            remarks=item.remarks,
            supporting_doc_submitted=item.supporting_doc_submitted,
            erp_updated_on=erp_updated_on,
            approval_emails_or_notes=approval_notes,
            supporting_docs_url=record.view_upload_files_url,
            voucher_url=record.source_url,
        )
        norm.source_hash = norm.compute_source_hash()
        lines.append(norm)

    return lines


def load_erp_export_rows(file_path: Path) -> list[NormalizedVoucherLine]:
    """Parse an ERP Excel export (16-column structure) into NormalizedVoucherLine records.

    Useful for reconciliation or offline testing; primary workflow retrieves records
    directly from Desire iERP via Playwright.
    """
    import pandas as pd  # only the offline-export path needs it; see _safe_float

    df = pd.read_excel(file_path)
    line_counter: dict[str, int] = {}
    lines: list[NormalizedVoucherLine] = []

    for _, row in df.iterrows():
        voucher_no = str(row.get("No", "")).strip()
        if not voucher_no or voucher_no.lower() == "nan":
            continue
        line_counter[voucher_no] = line_counter.get(voucher_no, 0) + 1
        line_no = line_counter[voucher_no]

        norm = NormalizedVoucherLine(
            voucher_id=voucher_no,
            line_no=line_no,
            voucher_no=voucher_no,
            employee_id="",
            employee_name=str(row.get("EmpName", "")).strip(),
            project_name=str(row.get("ProjectName", "")).strip(),
            voucher_date=str(row.get("Dt", "")).strip(),
            submission_date=str(row.get("Dt", "")).strip(),
            line_date=str(row.get("Dt", "")).strip(),
            expense_group=str(row.get("ExpenseName", "")).strip(),
            expense_subgroup=str(row.get("SubExpName", "")).strip(),
            amt_before_gst=_safe_float(row.get("AmtBeforeGST")),
            cgst_per=_safe_float(row.get("CGSTPer")),
            sgst_per=_safe_float(row.get("SGSTPer")),
            igst_per=_safe_float(row.get("IGSTPer")),
            cgst_amt=_safe_float(row.get("CGSTAmt")),
            sgst_amt=_safe_float(row.get("SGSTAmt")),
            igst_amt=_safe_float(row.get("IGSTAmt")),
            amount_including_tax=_safe_float(row.get("Amt")),
            voucher_total_amount=_safe_float(row.get("Amt")),
            payment_status=str(row.get("Voucher Status", "")).strip(),
            erp_workflow_status=str(row.get("ApprovedDisapprovedStatus", "")).strip(),
            remarks="",
            supporting_doc_submitted="",
            erp_updated_on="",
        )
        norm.source_hash = norm.compute_source_hash()
        lines.append(norm)

    return lines

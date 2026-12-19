"""Generate consolidated, Finance-ready Voucher_Verification_Report.xlsx."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from database.database import VoucherDatabase
from modules.voucher_validator import document_amount_for_display

import openpyxl
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

logger = logging.getLogger(__name__)

REPORT_COLUMNS: list[str] = [
    # Original ERP information (1-18)
    "Voucher ID",
    "Voucher Kind",
    "Line Item ID",
    "Employee ID",
    "Employee Name",
    "Project Name",
    "Voucher Date",
    "Expense Group",
    "Expense Subgroup",
    "Tour Details",
    "Amount Before GST",
    "CGST Percentage",
    "SGST Percentage",
    "IGST Percentage",
    "CGST Amount",
    "SGST Amount",
    "IGST Amount",
    "ERP Amount Including Tax",
    "Payment Status",
    "ERP Workflow Status",
    # Clickable iERP deep links (19-20)
    "Supporting Documents Link",
    "Voucher Link",
    # Supporting document information
    "Supporting Document Filename",
    "Supporting Document Type",
    "Extracted Vendor / Merchant",
    "Extracted Bill / Invoice Number",
    "Extracted Document Date",
    "Extracted Transaction Date",
    "Extracted Transaction Reference",
    "Extracted Amount",
    "Extracted Taxable Amount",
    "Extracted GST Amount",
    "Extracted Payment Method",
    "Extracted Payment Status",
    "Document Readability",
    "Extraction Confidence",
    "AI Requirements Met",
    "AI Relevance to Claim",
    "AI Alteration Signs",
    # Validation results
    "Employee Verification",
    "Project Verification",
    "Expense Group Verification",
    "Expense Subgroup Verification",
    "Date Verification",
    "Amount Verification",
    "Supporting Document Verification",
    "Duplicate Verification",
    "TA/DA Policy Verification",
    "Overall Validation Status",
    # Final AI recommendation (42-49)
    "Final Decision",
    "Decision Reason",
    "Detected Issues",
    "Uncertainties",
    "Required Action",
    "Gemini Analysis Reference",
    "Verification Timestamp",
    "Policy Version",
    # Human review (50-53)
    "Reviewer Decision",
    "Reviewer Name",
    "Reviewer Remarks",
    "Review Date",
]

TOUR_REPORT_COLUMNS: list[str] = [
    # Original ERP & Tour information
    "Voucher ID",
    "Voucher Kind",
    "Line Item ID",
    "Employee ID",
    "Employee Name",
    "Designation",
    "Project Name",
    "Voucher Date",
    "Visit Date",
    "Tour Type",
    "Voucher Category",
    "City Type",
    "From City / Place",
    "To City / Place",
    "Vehicle / Travel Mode",
    "Distance (KM)",
    "Expense Group",
    "Expense Subgroup",
    "Tour Details",
    "ERP Claimed Amount",
    "Master Allowed Amount",
    "Payment Status",
    "ERP Workflow Status",
    # Clickable iERP deep links
    "Supporting Documents Link",
    "Voucher Link",
    # Supporting document information
    "Supporting Document Filename",
    "Supporting Document Type",
    "Extracted Vendor / Merchant",
    "Extracted Bill / Invoice Number",
    "Extracted Document Date",
    "Extracted Transaction Date",
    "Extracted Transaction Reference",
    "Extracted Amount",
    "Extracted Payment Method",
    "Extracted Payment Status",
    "Document Readability",
    "Extraction Confidence",
    "AI Requirements Met",
    "AI Relevance to Claim",
    "AI Alteration Signs",
    # Validation results
    "Employee Verification",
    "Project Verification",
    "Expense Group Verification",
    "Expense Subgroup Verification",
    "Date Verification",
    "Amount Verification",
    "Supporting Document Verification",
    "Duplicate Verification",
    "TA/DA Policy Verification",
    "Overall Validation Status",
    # Final AI recommendation
    "Final Decision",
    "Decision Reason",
    "Detected Issues",
    "Uncertainties",
    "Required Action",
    "Gemini Analysis Reference",
    "Verification Timestamp",
    "Policy Version",
    # Human review
    "Reviewer Decision",
    "Reviewer Name",
    "Reviewer Remarks",
    "Review Date",
]

_INR_COLUMNS = {
    "Amount Before GST",
    "CGST Amount",
    "SGST Amount",
    "IGST Amount",
    "ERP Amount Including Tax",
    "ERP Claimed Amount",
    "Master Allowed Amount",
    "Extracted Amount",
    "Extracted Taxable Amount",
    "Extracted GST Amount",
}

_WRAP_COLUMNS = {
    "Tour Details",
    "From City / Place",
    "To City / Place",
    "Supporting Document Filename",
    "AI Requirements Met",
    "AI Relevance to Claim",
    "AI Alteration Signs",
    "Decision Reason",
    "Detected Issues",
    "Uncertainties",
    "Required Action",
    "Reviewer Remarks",
}


def _apply_hyperlink(cell: Any, url: str, label: str) -> None:
    """Render a cell as a clickable link to iERP, or a plain dash when no URL exists.

    The cell shows a short label rather than the raw URL so the report stays readable;
    the full URL is kept in the tooltip for anyone who needs to copy it.
    """
    url = (url or "").strip()
    if not url:
        cell.value = "—"
        cell.alignment = Alignment(horizontal="center", vertical="top")
        cell.font = Font(color="999999")
        return
    cell.value = label
    cell.hyperlink = url
    cell.font = Font(color="0563C1", underline="single")
    cell.alignment = Alignment(horizontal="left", vertical="top")


_LINK_COLUMNS = {
    "Supporting Documents Link",
    "Voucher Link",
}

_HUMAN_REVIEW_COLUMNS = {
    "Reviewer Decision",
    "Reviewer Name",
    "Reviewer Remarks",
    "Review Date",
}

# Section boundaries are resolved by column NAME, not a hardcoded index, so inserting
# or reordering a column can never silently mis-colour the banding.
_SECTION_STARTS: list[tuple[str, str]] = [
    ("Voucher ID", "1F4E78"),  # ERP Original
    ("Supporting Documents Link", "1F6F4A"),  # iERP Deep Links
    ("Supporting Document Filename", "2F5597"),  # Supporting Docs / AI Extraction
    ("Employee Verification", "3B3838"),  # Validation Checks
    ("Final Decision", "4B2C5E"),  # AI Recommendation
    ("Reviewer Decision", "385723"),  # Human Review
]


def _header_fill_for_col(col_idx: int, columns: list[str] = REPORT_COLUMNS) -> PatternFill:
    color = _SECTION_STARTS[0][1]
    for start_name, start_color in _SECTION_STARTS:
        if start_name in columns and col_idx >= columns.index(start_name) + 1:
            color = start_color
    return PatternFill(start_color=color, end_color=color, fill_type="solid")


def _load_existing_human_reviews(report_path: Path) -> dict[tuple[str, str], tuple[Any, Any, Any, Any]]:
    """Preserve human review columns if the report already exists."""
    reviews: dict[tuple[str, str], tuple[Any, Any, Any, Any]] = {}
    if not report_path.exists():
        return reviews
    try:
        wb = openpyxl.load_workbook(report_path, data_only=True)
        sheet_name = next(
            (s for s in ("Voucher_Verification", "Tour_Expense_Verification") if s in wb.sheetnames),
            None,
        )
        if sheet_name is None:
            return reviews
        ws = wb[sheet_name]
        headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
        idx = {h: i + 1 for i, h in enumerate(headers) if h}
        required = ("Voucher ID", "Line Item ID", "Reviewer Decision", "Reviewer Name", "Reviewer Remarks", "Review Date")
        if not all(col in idx for col in required):
            return reviews
        for r in range(2, ws.max_row + 1):
            vid = str(ws.cell(row=r, column=idx["Voucher ID"]).value or "").strip()
            lid = str(ws.cell(row=r, column=idx["Line Item ID"]).value or "").strip()
            vals = (
                ws.cell(row=r, column=idx["Reviewer Decision"]).value,
                ws.cell(row=r, column=idx["Reviewer Name"]).value,
                ws.cell(row=r, column=idx["Reviewer Remarks"]).value,
                ws.cell(row=r, column=idx["Review Date"]).value,
            )
            if vid and any(v is not None and str(v).strip() != "" for v in vals):
                reviews[(vid, lid)] = vals
    except Exception as exc:
        logger.warning("Could not read existing human reviews from %s: %s", report_path, exc)
    return reviews


def _join_unique(values: list[str | None]) -> str:
    seen: list[str] = []
    for v in values:
        if v is not None:
            s = str(v).strip()
            if s and s not in seen:
                seen.append(s)
    return " | ".join(seen)


def _sum_optional(values: list[Any]) -> float | None:
    nums = [float(v) for v in values if v is not None and str(v).strip() != ""]
    return round(sum(nums), 2) if nums else None


def _tour_details(raw: str | None) -> str:
    """One readable cell of tour context: who, where, when, how."""
    if not raw:
        return ""
    try:
        t = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    parts = [
        f"{t.get('tour_voucher_type', '')}".strip(),
        f"Category: {t['voucher_category']}" if t.get("voucher_category") else "",
        f"Designation: {t['designation']}" if t.get("designation") else "",
        f"Tour {t.get('from_date', '')} to {t.get('to_date', '')}" + (f" ({t['tour_hours']:g} h)" if t.get("tour_hours") is not None else ""),
        f"Row {t['row']} {t.get('visit_date', '')}: {t.get('from_place', '')} -> {t.get('to_place', '')}" if t.get("row") else "",
        f"City {t['city_type']}" if t.get("city_type") else "",
        f"{t.get('start_time', '')}-{t.get('end_time', '')}" if t.get("start_time") else "",
        f"By {t['traveling_by']}" if t.get("traveling_by") else "",
        f"{t['km']:g} km" if t.get("km") else "",
        "Night halt" if t.get("night_halt") else "",
    ]
    return " | ".join(p for p in parts if p)


def build_report_rows_from_db(
    db_target: Path | str | VoucherDatabase,
    voucher_ids: set[str] | None = None,
    voucher_kind: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read consolidated voucher line items and attachment details via VoucherDatabase.

    `voucher_ids` limits the report to those vouchers (one run); None = everything.
    `voucher_kind` ("cash" or "tour") separates Cash Payment and Tour Expense reports.
    """
    db = db_target if isinstance(db_target, VoucherDatabase) else VoucherDatabase(db_target)
    line_rows, att_rows = db.export_all_rows_for_report()
    if voucher_ids is not None:
        line_rows = [r for r in line_rows if dict(r)["voucher_id"] in voucher_ids]
        att_rows = [a for a in att_rows if dict(a)["voucher_id"] in voucher_ids]
    if voucher_kind is not None:
        want_tour = str(voucher_kind).lower().startswith("tour")
        line_rows = [
            r for r in line_rows
            if (dict(r).get("voucher_kind") == "Tour Expense") == want_tour
        ]
        allowed_vids = {dict(r)["voucher_id"] for r in line_rows}
        att_rows = [a for a in att_rows if dict(a)["voucher_id"] in allowed_vids]

    # Voucher-level iERP deep links, so the per-attachment sheet can link back too.
    support_url_by_voucher: dict[str, str] = {}
    for r in line_rows:
        url = dict(r).get("supporting_docs_url") or ""
        if url:
            support_url_by_voucher.setdefault(dict(r)["voucher_id"], url)

    att_by_voucher: dict[str, list[dict[str, Any]]] = {}
    attachment_detail_rows: list[dict[str, Any]] = []
    for a in att_rows:
        ad = dict(a)
        g = json.loads(ad["gemini_json"]) if ad.get("gemini_json") else {}
        ad["gemini_data"] = g
        att_by_voucher.setdefault(ad["voucher_id"], []).append(ad)
        attachment_detail_rows.append(
            {
                "Voucher ID": ad["voucher_id"],
                "Voucher No": ad.get("voucher_no", ""),
                "Attachment No": ad.get("attachment_no", ""),
                "Original Filename": ad.get("original_filename", ""),
                "File Type": ad.get("file_extension", ""),
                "SHA-256 Hash": ad.get("sha256_hash", ""),
                "Document Type": g.get("document_type", ""),
                "Vendor / Merchant": g.get("merchant_name", ""),
                "Bill / Invoice No": g.get("invoice_number", ""),
                "Document Date": g.get("document_date", ""),
                "Transaction Ref": g.get("transaction_reference", ""),
                "Extracted Amount": g.get("extracted_amount"),
                "Readability": g.get("readability", ""),
                "Confidence": g.get("extraction_confidence"),
                "Requirements Met": " | ".join(g.get("satisfies_requirements") or []),
                "Relevance": g.get("relevance_to_claim", ""),
                "Relevance Note": g.get("relevance_note", "") or "",
                "Alteration Signs": " | ".join(g.get("tampering_indicators") or []),
                "Approval Evidence": g.get("approval_evidence", "") or "",
                "Supporting Documents Link": support_url_by_voucher.get(ad["voucher_id"], ""),
                "Local Path": ad.get("local_path", ""),
                "Extraction Error": ad.get("extraction_error", ""),
            }
        )

    main_rows: list[dict[str, Any]] = []
    for r in line_rows:
        rd = dict(r)
        atts = att_by_voucher.get(rd["voucher_id"], [])
        g_list = [a.get("gemini_data") or {} for a in atts]
        val_map = json.loads(rd.get("validation_results_json") or "{}")
        issues = json.loads(rd.get("detected_issues_json") or "[]")
        uncertainties = json.loads(rd.get("uncertainties_json") or "[]")

        confidences = [
            float(g["extraction_confidence"])
            for g in g_list
            if g.get("extraction_confidence") is not None
        ]
        min_conf = round(min(confidences), 2) if confidences else None

        readabilities = [g.get("readability") for g in g_list if g.get("readability")]
        if any(rb == "Unreadable" for rb in readabilities):
            overall_readability = "Unreadable"
        elif any(rb == "Partially Readable" for rb in readabilities):
            overall_readability = "Partially Readable"
        elif readabilities:
            overall_readability = "Clear"
        else:
            overall_readability = "Not Available" if not atts else "Pending / Error"

        def val_status(key: str) -> str:
            entry = val_map.get(key)
            if isinstance(entry, dict):
                return entry.get("status", "")
            return str(entry or "")

        tour_ctx: dict[str, Any] = {}
        if rd.get("tour_json"):
            try:
                tour_ctx = json.loads(rd["tour_json"]) or {}
            except (TypeError, ValueError):
                tour_ctx = {}

        master_allowed = tour_ctx.get("master_allowed_amount")
        km_val = tour_ctx.get("km")

        main_rows.append(
            {
                "Voucher ID": rd["voucher_no"] or rd["voucher_id"],
                "Voucher Kind": rd.get("voucher_kind") or "Cash Payment",
                "Line Item ID": f"{rd['voucher_id']}#{rd['line_no']}",
                "Employee ID": rd.get("employee_id", ""),
                "Employee Name": rd.get("employee_name", ""),
                "Designation": tour_ctx.get("designation", ""),
                "Project Name": rd.get("project_name", ""),
                "Voucher Date": rd.get("voucher_date", ""),
                "Visit Date": tour_ctx.get("visit_date", "") or rd.get("line_date", ""),
                "Tour Type": tour_ctx.get("tour_voucher_type", ""),
                # Manual / DPMS / O&M, straight from iERP's list grid. It is the
                # first thing a reviewer needs: it says whether this claim was
                # ever supposed to carry a supporting document.
                "Voucher Category": tour_ctx.get("voucher_category", ""),
                "City Type": tour_ctx.get("city_type", ""),
                "From City / Place": tour_ctx.get("from_place", ""),
                "To City / Place": tour_ctx.get("to_place", ""),
                "Vehicle / Travel Mode": tour_ctx.get("traveling_by", ""),
                "Distance (KM)": float(km_val) if km_val else None,
                "Expense Group": rd.get("expense_group", ""),
                "Expense Subgroup": rd.get("expense_subgroup", ""),
                "Tour Details": _tour_details(rd.get("tour_json")),
                "Amount Before GST": rd.get("amt_before_gst", 0.0),
                "CGST Percentage": rd.get("cgst_per", 0.0),
                "SGST Percentage": rd.get("sgst_per", 0.0),
                "IGST Percentage": rd.get("igst_per", 0.0),
                "CGST Amount": rd.get("cgst_amt", 0.0),
                "SGST Amount": rd.get("sgst_amt", 0.0),
                "IGST Amount": rd.get("igst_amt", 0.0),
                "ERP Amount Including Tax": rd.get("amount_including_tax", 0.0),
                "ERP Claimed Amount": rd.get("amount_including_tax", 0.0),
                "Master Allowed Amount": float(master_allowed) if master_allowed is not None else None,
                "Payment Status": rd.get("payment_status", ""),
                "ERP Workflow Status": rd.get("erp_workflow_status", ""),
                "Supporting Documents Link": rd.get("supporting_docs_url", "") or "",
                "Voucher Link": rd.get("voucher_url", "") or "",
                "Supporting Document Filename": _join_unique([a.get("original_filename") for a in atts]),
                "Supporting Document Type": _join_unique([g.get("document_type") for g in g_list]),
                "Extracted Vendor / Merchant": _join_unique([g.get("merchant_name") for g in g_list]),
                "Extracted Bill / Invoice Number": _join_unique([g.get("invoice_number") for g in g_list]),
                "Extracted Document Date": _join_unique([g.get("document_date") for g in g_list]),
                "Extracted Transaction Date": _join_unique([g.get("transaction_date") for g in g_list]),
                "Extracted Transaction Reference": _join_unique([g.get("transaction_reference") for g in g_list]),
                # Not a running total: an invoice, its UPI screenshot and the
                # cash voucher signed for it are one expense shown three ways.
                "Extracted Amount": document_amount_for_display(
                    [g.get("extracted_amount") for g in g_list if g.get("extracted_amount") is not None],
                    float(rd.get("amount_including_tax", 0.0) or 0.0),
                    1.0,
                ),
                "Extracted Taxable Amount": _sum_optional([g.get("taxable_amount") for g in g_list]),
                "Extracted GST Amount": _sum_optional([g.get("gst_amount") for g in g_list]),
                "Extracted Payment Method": _join_unique([g.get("payment_method") for g in g_list]),
                "Extracted Payment Status": _join_unique([g.get("payment_status_visible") for g in g_list]),
                "Document Readability": overall_readability,
                "Extraction Confidence": min_conf,
                "AI Requirements Met": _join_unique(
                    [c for g in g_list for c in (g.get("satisfies_requirements") or [])]
                ),
                "AI Relevance to Claim": _join_unique(
                    [
                        f"{a.get('original_filename')}: {g.get('relevance_to_claim')}"
                        for a, g in zip(atts, g_list)
                        if g.get("relevance_to_claim")
                    ]
                ),
                "AI Alteration Signs": _join_unique(
                    [s for g in g_list for s in (g.get("tampering_indicators") or [])]
                ),
                "Employee Verification": val_status("employee_verification"),
                "Project Verification": val_status("project_verification"),
                "Expense Group Verification": val_status("expense_group_verification"),
                "Expense Subgroup Verification": val_status("expense_subgroup_verification"),
                "Date Verification": val_status("date_verification"),
                "Amount Verification": val_status("amount_verification"),
                "Supporting Document Verification": val_status("supporting_doc_verification"),
                "Duplicate Verification": val_status("duplicate_verification"),
                "TA/DA Policy Verification": val_status("tada_verification") or "N/A",
                "Overall Validation Status": rd.get("processing_status", ""),
                "Final Decision": rd.get("last_decision", ""),
                "Decision Reason": rd.get("decision_reason", ""),
                "Detected Issues": "; ".join(issues),
                "Uncertainties": "; ".join(uncertainties),
                "Required Action": rd.get("required_action", ""),
                "Gemini Analysis Reference": rd.get("gemini_analysis_ref", ""),
                "Verification Timestamp": rd.get("last_processed_at", ""),
                "Policy Version": rd.get("policy_version", ""),
                "Reviewer Decision": rd.get("reviewer_decision", "") or "",
                "Reviewer Name": rd.get("reviewer_name", "") or "",
                "Reviewer Remarks": rd.get("reviewer_remarks", "") or "",
                "Review Date": rd.get("review_date", "") or "",
            }
        )

    return main_rows, attachment_detail_rows


def generate_verification_report(
    report_path: Path,
    rows: list[dict[str, Any]],
    attachment_rows: list[dict[str, Any]] | None = None,
    review_sources: list[Path] | None = None,
    voucher_kind: str | None = None,
) -> Path:
    """Write formatted Excel report safely (with locked-file fallback).

    Cash Payment reports use the `Voucher_Verification` sheet and `REPORT_COLUMNS`.
    Tour Expense reports (`voucher_kind="tour"`) use the `Tour_Expense_Verification`
    sheet and `TOUR_REPORT_COLUMNS`, completely separate from Cash Payment reports.

    Human Review columns are carried forward from `report_path` and from any
    `review_sources` (e.g. the run report and the full-history report), so a
    review typed into either file survives the next run.
    """
    report_path.parent.mkdir(parents=True, exist_ok=True)
    existing_reviews: dict[tuple[str, str], tuple[Any, Any, Any, Any]] = {}
    for src in [*(review_sources or []), report_path]:
        existing_reviews.update(_load_existing_human_reviews(src))

    is_tour = str(voucher_kind or "").lower().startswith("tour")
    columns = TOUR_REPORT_COLUMNS if is_tour else REPORT_COLUMNS
    sheet_name = "Tour_Expense_Verification" if is_tour else "Voucher_Verification"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name

    thin_side = Side(style="thin", color="D9D9D9")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    # Header Row
    for col_idx, col_name in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=col_idx, value=col_name)
        cell.fill = _header_fill_for_col(col_idx, columns)
        cell.font = Font(color="FFFFFF", bold=True, size=10)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = cell_border
    ws.row_dimensions[1].height = 30

    # Data Rows
    for row_idx, row_data in enumerate(rows, start=2):
        key = (str(row_data.get("Voucher ID", "")).strip(), str(row_data.get("Line Item ID", "")).strip())
        if key in existing_reviews:
            r_dec, r_name, r_rem, r_date = existing_reviews[key]
            row_data["Reviewer Decision"] = r_dec or ""
            row_data["Reviewer Name"] = r_name or ""
            row_data["Reviewer Remarks"] = r_rem or ""
            row_data["Review Date"] = r_date or ""

        for col_idx, col_name in enumerate(columns, start=1):
            val = row_data.get(col_name, "")
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.border = cell_border

            if col_name in _LINK_COLUMNS:
                _apply_hyperlink(
                    cell,
                    url=str(val or ""),
                    label="Open Supportings" if col_name == "Supporting Documents Link" else "Open Voucher",
                )
            elif col_name in _INR_COLUMNS and isinstance(val, (int, float)):
                cell.number_format = "₹#,##0.00"
                cell.alignment = Alignment(horizontal="right", vertical="top")
            elif col_name in {"CGST Percentage", "SGST Percentage", "IGST Percentage", "Extraction Confidence", "Distance (KM)"} and isinstance(val, (int, float)):
                cell.number_format = "0.00"
                cell.alignment = Alignment(horizontal="right", vertical="top")
            elif col_name in _WRAP_COLUMNS:
                cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            elif col_name in _HUMAN_REVIEW_COLUMNS:
                # Subtle tint on Human Review input cells
                cell.fill = PatternFill(start_color="F2F8EE", end_color="F2F8EE", fill_type="solid")
                cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            else:
                cell.alignment = Alignment(horizontal="left", vertical="top")

    last_row = max(2, len(rows) + 1)
    last_col_letter = get_column_letter(len(columns))
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{last_col_letter}{last_row}"

    # Conditional formatting for Final Decision column
    decision_col_idx = columns.index("Final Decision") + 1
    decision_col_letter = get_column_letter(decision_col_idx)
    decision_range = f"{decision_col_letter}2:{decision_col_letter}{last_row}"

    ws.conditional_formatting.add(
        decision_range,
        CellIsRule(
            operator="equal",
            formula=['"APPROVE"'],
            fill=PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid"),
            font=Font(color="006100", bold=True),
        ),
    )
    ws.conditional_formatting.add(
        decision_range,
        CellIsRule(
            operator="equal",
            formula=['"DISAPPROVE"'],
            fill=PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid"),
            font=Font(color="9C0006", bold=True),
        ),
    )
    ws.conditional_formatting.add(
        decision_range,
        CellIsRule(
            operator="equal",
            formula=['"SUSPECT"'],
            fill=PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid"),
            font=Font(color="9C6500", bold=True),
        ),
    )

    # Column widths
    for col_idx, col_name in enumerate(columns, start=1):
        max_len = len(col_name)
        for r_idx in range(2, len(rows) + 2):
            v = ws.cell(row=r_idx, column=col_idx).value
            if v is not None:
                max_len = max(max_len, min(len(str(v)), 48))
        width = min(max(max_len + 4, 14), 50)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # Optional secondary sheet preserving granular per-attachment records
    if attachment_rows:
        ws_att = wb.create_sheet("Attachments_Detail")
        att_headers = list(attachment_rows[0].keys())
        for c_idx, h in enumerate(att_headers, start=1):
            cell = ws_att.cell(row=1, column=c_idx, value=h)
            cell.fill = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
            cell.font = Font(color="FFFFFF", bold=True)
        for r_idx, a_row in enumerate(attachment_rows, start=2):
            for c_idx, h in enumerate(att_headers, start=1):
                c = ws_att.cell(row=r_idx, column=c_idx, value=a_row.get(h, ""))
                if h in _LINK_COLUMNS:
                    _apply_hyperlink(c, url=str(a_row.get(h, "") or ""), label="Open Supportings")
                elif h == "Extracted Amount" and isinstance(c.value, (int, float)):
                    c.number_format = "₹#,##0.00"
        ws_att.freeze_panes = "A2"
        ws_att.auto_filter.ref = f"A1:{get_column_letter(len(att_headers))}{len(attachment_rows) + 1}"
        for c_idx, h in enumerate(att_headers, start=1):
            ws_att.column_dimensions[get_column_letter(c_idx)].width = max(len(h) + 5, 18)

    try:
        wb.save(report_path)
        return report_path
    except PermissionError:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        fallback_path = report_path.with_name(f"{report_path.stem}_{stamp}{report_path.suffix}")
        logger.warning(
            "Target Excel report is open/locked (%s). Saving to fallback: %s",
            report_path,
            fallback_path,
        )
        wb.save(fallback_path)
        return fallback_path

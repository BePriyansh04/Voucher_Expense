"""Tests for Voucher_Verification_Report.xlsx generation and human review preservation."""

from __future__ import annotations

from pathlib import Path

import openpyxl

from database.database import VoucherDatabase
from modules.excel_report import (
    REPORT_COLUMNS,
    build_report_rows_from_db,
    generate_verification_report,
)


def test_excel_report_columns_formatting_and_human_review_preservation(tmp_path: Path) -> None:
    db_path = tmp_path / "report_test.db"
    db = VoucherDatabase(db_path)
    db.start_run("run-rep")
    db.upsert_attachment(
        {
            "voucher_id": "vid-rep-1",
            "attachment_no": "1",
            "sha256_hash": "abc123",
            "voucher_no": "GPV/200/26-27",
            "original_filename": "invoice_1.pdf",
            "saved_filename": "1_invoice_1.pdf",
            "local_path": "downloaded_data/supporting_documents/1_invoice_1.pdf",
            "file_extension": "pdf",
            "file_size_bytes": 1024,
            "gemini_data": {
                "document_type": "GST Invoice",
                "merchant_name": "ABC Hardware",
                "invoice_number": "INV-1",
                "document_date": "2026-11-26",
                "extracted_amount": 1180.0,
                "taxable_amount": 1000.0,
                "gst_amount": 180.0,
                "readability": "Clear",
                "extraction_confidence": 0.95,
            },
            "gemini_model": "gemini-4-hydrogen",
        }
    )
    db.save_line_item_result(
        run_id="run-rep",
        change_reason="new",
        item_data={
            "voucher_id": "vid-rep-1",
            "line_no": 1,
            "voucher_no": "GPV/200/26-27",
            "employee_id": "1962",
            "employee_name": "Ajay Kumar Yadav",
            "project_name": "O&M UPC SWSM Varanasi",
            "voucher_date": "27-Nov-2026",
            "expense_group": "Consumable Material Expense",
            "expense_subgroup": "Material Used at site Expense",
            "amt_before_gst": 1000.0,
            "cgst_per": 9.0,
            "sgst_per": 9.0,
            "igst_per": 0.0,
            "cgst_amt": 90.0,
            "sgst_amt": 90.0,
            "igst_amt": 0.0,
            "amount_including_tax": 1180.0,
            "payment_status": "Pending",
            "erp_workflow_status": "Open",
            "source_hash": "src-1",
            "attachment_hashes": ["abc123"],
            "policy_version": "v1.0-Desire-Approved",
            "processing_status": "PASSED",
            "last_decision": "APPROVE",
            "decision_reason": "All checks passed",
            "validation_results": {"employee_verification": {"status": "PASS"}},
        },
    )

    main_rows, att_rows = build_report_rows_from_db(db_path)
    out_xlsx = tmp_path / "Voucher_Verification_Report.xlsx"
    saved = generate_verification_report(out_xlsx, main_rows, att_rows)
    assert saved == out_xlsx
    assert out_xlsx.exists()

    wb = openpyxl.load_workbook(out_xlsx)
    assert "Voucher_Verification" in wb.sheetnames
    assert "Attachments_Detail" in wb.sheetnames
    ws = wb["Voucher_Verification"]
    headers = [ws.cell(row=1, column=c).value for c in range(1, len(REPORT_COLUMNS) + 1)]
    assert headers == REPORT_COLUMNS
    assert ws.freeze_panes == "C2"
    assert ws.auto_filter.ref is not None

    # Simulate human reviewer entering decision & remarks, then regenerate report
    ws.cell(row=2, column=REPORT_COLUMNS.index("Reviewer Decision") + 1, value="APPROVED")
    ws.cell(row=2, column=REPORT_COLUMNS.index("Reviewer Name") + 1, value="Finance Lead")
    ws.cell(row=2, column=REPORT_COLUMNS.index("Reviewer Remarks") + 1, value="Verified OK")
    wb.save(out_xlsx)

    main_rows2, att_rows2 = build_report_rows_from_db(db_path)
    generate_verification_report(out_xlsx, main_rows2, att_rows2)
    wb2 = openpyxl.load_workbook(out_xlsx)
    ws2 = wb2["Voucher_Verification"]
    assert ws2.cell(row=2, column=REPORT_COLUMNS.index("Reviewer Decision") + 1).value == "APPROVED"
    assert ws2.cell(row=2, column=REPORT_COLUMNS.index("Reviewer Remarks") + 1).value == "Verified OK"

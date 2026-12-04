"""Tests for data_processor and SQLite incremental tracking."""

from __future__ import annotations

from pathlib import Path

from database.database import VoucherDatabase
from erp.fetch_vouchers import VoucherLineItem, VoucherRecord, VoucherWorkflowEntry
from modules.data_processor import normalize_voucher_record


def test_multiple_line_items_preserved_separately() -> None:
    record = VoucherRecord(
        voucher_id="vid-multi-001",
        voucher_no="GPV/15080/26-27",
        source_url="https://ierp.desireenergy.in/DesireERP/General/CashPayVoucher.aspx?voucherId=vid-multi-001",
        project_name="O&M UPC SWSM Varanasi",
        voucher_date="27-Nov-2026",
        submission_date="27-Nov-2026",
        employee_id="1962",
        employee_name="Ajay Kumar Yadav",
        total_amount=1500.0,
        line_items=[
            VoucherLineItem(
                line_no=1,
                voucher_id="vid-multi-001",
                voucher_no="GPV/15080/26-27",
                line_date="26-Nov-2026",
                expense_group="Operation & Maintenance",
                expense_subgroup="Wages & labour hiring charge",
                amt_before_gst=1200.0,
                amount=1200.0,
            ),
            VoucherLineItem(
                line_no=2,
                voucher_id="vid-multi-001",
                voucher_no="GPV/15080/26-27",
                line_date="26-Nov-2026",
                expense_group="Consumable Material Expense",
                expense_subgroup="Material Used at site Expense",
                amt_before_gst=254.24,
                sgst_amount=22.88,
                cgst_amount=22.88,
                amount=300.0,
            ),
        ],
        workflow_history=[
            VoucherWorkflowEntry(
                ln_no="1",
                voucher_type="Cash",
                action="Voucher Send",
                approved_disapproved="Open",
                updated_on="27-11-2026 10:35:53",
            )
        ],
    )

    lines = normalize_voucher_record(record)
    assert len(lines) == 2
    assert lines[0].line_no == 1
    assert lines[1].line_no == 2
    assert lines[0].voucher_id == lines[1].voucher_id == "vid-multi-001"
    assert lines[0].source_hash != lines[1].source_hash
    assert lines[0].erp_workflow_status == "Open"


def test_incremental_processing_avoids_reprocessing_and_preserves_history(tmp_path: Path) -> None:
    db = VoucherDatabase(tmp_path / "test_agent.db")
    db.start_run("run-1")

    needed, reason = db.needs_processing(
        voucher_id="vid-1",
        line_no=1,
        source_hash="hash-v1",
        attachment_hashes=["att-h1"],
        policy_version="v1.0",
    )
    assert needed is True
    assert reason == "new"

    db.save_line_item_result(
        run_id="run-1",
        change_reason=reason,
        item_data={
            "voucher_id": "vid-1",
            "line_no": 1,
            "voucher_no": "GPV/1/26-27",
            "source_hash": "hash-v1",
            "attachment_hashes": ["att-h1"],
            "policy_version": "v1.0",
            "processing_status": "PASSED",
            "last_decision": "APPROVE",
            "decision_reason": "Clear",
        },
    )

    # Second run without changes -> skipped
    needed2, reason2 = db.needs_processing(
        voucher_id="vid-1",
        line_no=1,
        source_hash="hash-v1",
        attachment_hashes=["att-h1"],
        policy_version="v1.0",
    )
    assert needed2 is False
    assert reason2 == "unchanged"

    # Policy version change -> reprocessed, history retains BOTH runs
    needed3, reason3 = db.needs_processing(
        voucher_id="vid-1",
        line_no=1,
        source_hash="hash-v1",
        attachment_hashes=["att-h1"],
        policy_version="v1.1",
    )
    assert needed3 is True
    assert reason3 == "policy_version_changed"

    db.save_line_item_result(
        run_id="run-2",
        change_reason=reason3,
        item_data={
            "voucher_id": "vid-1",
            "line_no": 1,
            "voucher_no": "GPV/1/26-27",
            "source_hash": "hash-v1",
            "attachment_hashes": ["att-h1"],
            "policy_version": "v1.1",
            "processing_status": "NEEDS_REVIEW",
            "last_decision": "SUSPECT",
            "decision_reason": "Policy updated",
        },
    )

    history = db.get_history_for_voucher("vid-1")
    assert len(history) == 2
    assert history[0]["final_decision"] == "APPROVE"
    assert history[1]["final_decision"] == "SUSPECT"

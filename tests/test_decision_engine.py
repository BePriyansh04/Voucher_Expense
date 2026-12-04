"""Tests for decision precedence and SUSPECT conditions."""

from __future__ import annotations

from pathlib import Path

from modules.ai_verifier import AnalyzedAttachment, VoucherEvidenceBundle
from modules.decision_engine import decide_voucher_line
from modules.master_rules import create_master_rules_workbook, load_expense_rules
from modules.voucher_validator import validate_voucher_line
from tests.test_voucher_validator import _clear_bill_and_upi, _sample_line


def test_unreadable_document_unclear_ref_missing_merchant_gemini_error(tmp_path: Path) -> None:
    master_path = tmp_path / "Expense_Rules_Master.xlsx"
    create_master_rules_workbook(master_path, overwrite=True)
    rules = load_expense_rules(master_path)
    line = _sample_line()

    # Unreadable document -> SUSPECT
    ev_unreadable = VoucherEvidenceBundle(
        voucher_id="vid-100",
        voucher_no="GPV/100/26-27",
        attachments=[
            AnalyzedAttachment(
                attachment_no="1",
                original_filename="blurry.jpg",
                local_path="blurry.jpg",
                file_extension="jpg",
                sha256_hash="sha-blur",
                is_supported=True,
                is_readable=False,
                gemini_status="SKIPPED",
                error_message="Corrupt image",
            )
        ],
    )
    assert decide_voucher_line(validate_voucher_line(line, ev_unreadable, rules, [])).final_decision == "SUSPECT"

    # Unclear transaction reference -> SUSPECT
    ev_unclear_ref = _clear_bill_and_upi()
    ev_unclear_ref.attachments[1].gemini_data["transaction_reference"] = None
    assert decide_voucher_line(validate_voucher_line(line, ev_unclear_ref, rules, [])).final_decision == "SUSPECT"

    # Merchant cannot be identified -> SUSPECT
    ev_no_merch = _clear_bill_and_upi()
    ev_no_merch.attachments[0].gemini_data["merchant_name"] = None
    ev_no_merch.attachments[1].gemini_data["merchant_name"] = None
    assert decide_voucher_line(validate_voucher_line(line, ev_no_merch, rules, [])).final_decision == "SUSPECT"

    # Gemini API unavailable -> SUSPECT
    ev_gem_err = VoucherEvidenceBundle(
        voucher_id="vid-100",
        voucher_no="GPV/100/26-27",
        attachments=[
            AnalyzedAttachment(
                attachment_no="1",
                original_filename="bill.pdf",
                local_path="bill.pdf",
                file_extension="pdf",
                sha256_hash="sha-1",
                is_supported=True,
                is_readable=True,
                gemini_status="ERROR",
                error_message="429 Rate Limit",
            )
        ],
        technical_errors=["bill.pdf: 429 Rate Limit"],
    )
    assert decide_voucher_line(validate_voucher_line(line, ev_gem_err, rules, [])).final_decision == "SUSPECT"


def test_amount_mismatch_plus_unreadable_doc_precedence(tmp_path: Path) -> None:
    master_path = tmp_path / "Expense_Rules_Master.xlsx"
    create_master_rules_workbook(master_path, overwrite=True)
    rules = load_expense_rules(master_path)
    line = _sample_line(amount_including_tax=2500.0, voucher_total_amount=2500.0)

    ev = _clear_bill_and_upi(amount=1200.0)
    ev.attachments[1].gemini_data["readability"] = "Unreadable"
    ev.attachments[1].gemini_data["extraction_confidence"] = 0.2

    decision = decide_voucher_line(validate_voucher_line(line, ev, rules, []))
    assert decision.final_decision == "DISAPPROVE"
    assert len(decision.detected_issues) >= 1
    assert len(decision.uncertainties) >= 1


def test_missing_optional_supporting_document_applies_policy(tmp_path: Path) -> None:
    master_path = tmp_path / "Expense_Rules_Master.xlsx"
    create_master_rules_workbook(master_path, overwrite=True)
    rules = load_expense_rules(master_path)

    # Mark a subgroup optional in memory to test policy branching
    for req in rules.supporting_requirements.values():
        if "refreshment" in req.expense_subgroup.lower():
            req.mandatory = False

    line = _sample_line(
        expense_group="Food & Facility Expense",
        expense_subgroup="Refreshment Expense",
        amount_including_tax=300.0,
        amt_before_gst=300.0,
        voucher_total_amount=300.0,
    )
    ev = VoucherEvidenceBundle(voucher_id="vid-100", voucher_no="GPV/100/26-27", attachments=[])
    res = decide_voucher_line(validate_voucher_line(line, ev, rules, []))
    assert res.final_decision == "SUSPECT"
    assert not res.detected_issues

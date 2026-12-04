"""Tests for Desire Energy policy master rules, validation engine, and duplicate checks."""

from __future__ import annotations

from pathlib import Path

from modules.ai_verifier import AnalyzedAttachment, VoucherEvidenceBundle
from modules.data_processor import NormalizedVoucherLine
from modules.decision_engine import decide_voucher_line
from modules.master_rules import ExpenseRules, create_master_rules_workbook, load_expense_rules
from modules.voucher_validator import validate_voucher_line


def _base_rules(tmp_path: Path) -> ExpenseRules:
    master_path = tmp_path / "Expense_Rules_Master.xlsx"
    create_master_rules_workbook(master_path, overwrite=True)
    return load_expense_rules(master_path)


def _sample_line(**overrides) -> NormalizedVoucherLine:
    defaults = {
        "voucher_id": "vid-100",
        "line_no": 1,
        "voucher_no": "GPV/100/26-27",
        "employee_id": "1962",
        "employee_name": "Ajay Kumar Yadav",
        "project_name": "O&M UPC SWSM Varanasi",
        "voucher_date": "27-Nov-2026",
        "submission_date": "27-Nov-2026",
        "line_date": "26-Nov-2026",
        "expense_group": "Power & Fuel Expense",
        "expense_subgroup": "Diesel & Petrol Expense",
        "amt_before_gst": 2500.0,
        "cgst_per": 0.0,
        "sgst_per": 0.0,
        "igst_per": 0.0,
        "cgst_amt": 0.0,
        "sgst_amt": 0.0,
        "igst_amt": 0.0,
        "amount_including_tax": 2500.0,
        "voucher_total_amount": 2500.0,
        "payment_status": "Pending",
        "erp_workflow_status": "Open",
        "remarks": "DG set diesel",
        "supporting_doc_submitted": "Yes",
        "erp_updated_on": "27-11-2026",
    }
    defaults.update(overrides)
    return NormalizedVoucherLine(**defaults)


def _clear_bill_and_upi(amount: float = 2500.0, doc_date: str = "2026-11-26") -> VoucherEvidenceBundle:
    return VoucherEvidenceBundle(
        voucher_id="vid-100",
        voucher_no="GPV/100/26-27",
        attachments=[
            AnalyzedAttachment(
                attachment_no="1",
                original_filename="fuel_bill.pdf",
                local_path="fuel_bill.pdf",
                file_extension="pdf",
                sha256_hash="sha-bill-1",
                is_supported=True,
                is_readable=True,
                gemini_status="SUCCESS",
                gemini_model="gemini-4-hydrogen",
                gemini_data={
                    "document_type": "Non-GST Bill",
                    "merchant_name": "Indian Oil Pump",
                    "invoice_number": "INV-9001",
                    "document_date": doc_date,
                    "extracted_amount": amount,
                    "has_seal_or_signature": True,
                    "satisfies_requirements": ["Invoice & Payment Proof"],
                    "readability": "Clear",
                    "extraction_confidence": 0.96,
                    "uncertainties": [],
                },
            ),
            AnalyzedAttachment(
                attachment_no="2",
                original_filename="upi.jpeg",
                local_path="upi.jpeg",
                file_extension="jpeg",
                sha256_hash="sha-upi-1",
                is_supported=True,
                is_readable=True,
                gemini_status="SUCCESS",
                gemini_model="gemini-4-hydrogen",
                gemini_data={
                    "document_type": "UPI Payment Screenshot",
                    "merchant_name": "Indian Oil Pump",
                    "transaction_date": doc_date,
                    "transaction_reference": "UTR987654321",
                    "extracted_amount": amount,
                    "payment_method": "UPI",
                    "payment_status_visible": "Successful",
                    "satisfies_requirements": ["Invoice & Payment Proof"],
                    "readability": "Clear",
                    "extraction_confidence": 0.94,
                    "uncertainties": [],
                },
            ),
        ],
    )


def test_scenario_all_clear_approve(tmp_path: Path) -> None:
    rules = _base_rules(tmp_path)
    line = _sample_line()
    evidence = _clear_bill_and_upi()
    report = validate_voucher_line(line, evidence, rules, historical_claims=[])
    decision = decide_voucher_line(report)
    assert decision.final_decision == "APPROVE"


def test_scenario_sealed_invoice_under_5000_exempts_upi(tmp_path: Path) -> None:
    rules = _base_rules(tmp_path)
    line = _sample_line(amount_including_tax=3500.0, amt_before_gst=3500.0, voucher_total_amount=3500.0)
    evidence = VoucherEvidenceBundle(
        voucher_id="vid-100",
        voucher_no="GPV/100/26-27",
        attachments=[_clear_bill_and_upi(amount=3500.0).attachments[0]],
    )
    report = validate_voucher_line(line, evidence, rules, historical_claims=[])
    decision = decide_voucher_line(report)
    assert decision.final_decision == "APPROVE"


def test_scenario_incorrect_group_and_subgroup(tmp_path: Path) -> None:
    rules = _base_rules(tmp_path)
    line_bad_grp = _sample_line(expense_group="Fake Unknown Group")
    res_grp = decide_voucher_line(validate_voucher_line(line_bad_grp, _clear_bill_and_upi(), rules, []))
    assert res_grp.final_decision == "DISAPPROVE"

    line_bad_sub = _sample_line(expense_group="Power & Fuel Expense", expense_subgroup="Birthday celebrations Expense")
    res_sub = decide_voucher_line(validate_voucher_line(line_bad_sub, _clear_bill_and_upi(), rules, []))
    assert res_sub.final_decision == "DISAPPROVE"


def test_scenario_invalid_project_when_master_populated(tmp_path: Path) -> None:
    rules = _base_rules(tmp_path)
    rules.strict_employee_project_master = True
    rules.employee_projects = [
        {
            "employee_id": "1962",
            "employee_name": "Ajay Kumar Yadav",
            "project_name": "Approved Project A",
            "active": "YES",
            "valid_from": "",
            "valid_to": "",
        }
    ]
    line = _sample_line(project_name="Unauthorized Project X")
    res = decide_voucher_line(validate_voucher_line(line, _clear_bill_and_upi(), rules, []))
    assert res.final_decision == "DISAPPROVE"
    assert any("not assigned/active" in issue for issue in res.detected_issues)


def test_scenario_amount_mismatch_disapprove(tmp_path: Path) -> None:
    rules = _base_rules(tmp_path)
    line = _sample_line(amount_including_tax=2500.0, voucher_total_amount=2500.0)
    evidence = _clear_bill_and_upi(amount=1800.0)
    res = decide_voucher_line(validate_voucher_line(line, evidence, rules, []))
    assert res.final_decision == "DISAPPROVE"
    assert any("Amount mismatch" in i for i in res.detected_issues)


def test_scenario_missing_mandatory_bill_and_missing_upi(tmp_path: Path) -> None:
    rules = _base_rules(tmp_path)
    line = _sample_line(amount_including_tax=2500.0, voucher_total_amount=2500.0)
    # Missing all attachments
    empty_ev = VoucherEvidenceBundle(voucher_id="vid-100", voucher_no="GPV/100/26-27", attachments=[])
    res_missing = decide_voucher_line(validate_voucher_line(line, empty_ev, rules, []))
    assert res_missing.final_decision == "DISAPPROVE"

    # Unsealed bill > 2000 missing UPI proof -> DISAPPROVE
    unsealed_bill = _clear_bill_and_upi(amount=2500.0).attachments[0]
    unsealed_bill.gemini_data["has_seal_or_signature"] = False
    ev_no_upi = VoucherEvidenceBundle(voucher_id="vid-100", voucher_no="GPV/100/26-27", attachments=[unsealed_bill])
    res_no_upi = decide_voucher_line(validate_voucher_line(line, ev_no_upi, rules, []))
    assert res_no_upi.final_decision == "DISAPPROVE"
    assert any("payment proof" in i.lower() for i in res_no_upi.detected_issues)


def test_scenario_cash_over_2000_and_voucher_over_1_lakh(tmp_path: Path) -> None:
    rules = _base_rules(tmp_path)
    line_cash = _sample_line(amount_including_tax=3000.0, voucher_total_amount=3000.0)
    ev_cash = _clear_bill_and_upi(amount=3000.0)
    ev_cash.attachments[1].gemini_data["payment_method"] = "Cash"
    res_cash = decide_voucher_line(validate_voucher_line(line_cash, ev_cash, rules, []))
    assert res_cash.final_decision == "DISAPPROVE"
    assert any("2,000" in i for i in res_cash.detected_issues)

    line_over = _sample_line(amount_including_tax=120000.0, voucher_total_amount=120000.0)
    res_over = decide_voucher_line(validate_voucher_line(line_over, _clear_bill_and_upi(amount=120000.0), rules, []))
    assert res_over.final_decision == "DISAPPROVE"
    assert any("100,000" in i for i in res_over.detected_issues)


def test_scenario_duplicates_confirmed_vs_potential(tmp_path: Path) -> None:
    rules = _base_rules(tmp_path)
    line = _sample_line()
    evidence = _clear_bill_and_upi()

    # Confirmed duplicate via transaction reference in another voucher
    hist_confirmed = [
        {
            "voucher_id": "vid-other",
            "voucher_no": "GPV/050/26-27",
            "sha256_hash": "diff-hash",
            "gemini_data": {"transaction_reference": "UTR987654321"},
        }
    ]
    res_conf = decide_voucher_line(validate_voucher_line(line, evidence, rules, hist_confirmed))
    assert res_conf.final_decision == "DISAPPROVE"

    # Potential duplicate via merchant + date + amount only
    hist_potential = [
        {
            "voucher_id": "vid-other-2",
            "voucher_no": "GPV/051/26-27",
            "sha256_hash": "diff-hash-2",
            "gemini_data": {
                "merchant_name": "Indian Oil Pump",
                "document_date": "2026-11-26",
                "extracted_amount": 2500.0,
            },
        }
    ]
    res_pot = decide_voucher_line(validate_voucher_line(line, evidence, rules, hist_potential))
    assert res_pot.final_decision == "SUSPECT"

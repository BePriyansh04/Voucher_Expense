"""How many proofs a cash claim needs, what one expense adds up to, and
whether a date that reads as years old was read right at all.

Accounts' rules, taken from the way the vouchers are actually reviewed:

* at or under the cash limit, any ONE of a UPI, a cash voucher, an invoice or
  a bill settles the claim;
* above it, the claim needs BOTH a payment proof and a bill, each accounting
  for the whole amount, however the employee splits it between documents;
* on an O&M project every claim carries a GPS photo.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from modules.decision_engine import decide_voucher_line
from modules.master_rules import create_master_rules_workbook, load_expense_rules
from modules.voucher_validator import (
    _filename_date,
    _year_misread,
    document_amount_for_display,
    validate_voucher_line,
)
from tests.test_gemini_reading import _ai_att
from tests.test_voucher_validator import _sample_line

from modules.ai_verifier import VoucherEvidenceBundle


def _rules(tmp_path: Path):
    return load_expense_rules(create_master_rules_workbook(tmp_path / "rules.xlsx"))


def _bundle(*atts) -> VoucherEvidenceBundle:
    return VoucherEvidenceBundle(
        voucher_id="vid-1", voucher_no="GPV/1/26-27", attachments=list(atts)
    )


def _line(amount: float, **extra):
    return _sample_line(
        expense_group="Repair & Maintenance Vehicle",
        expense_subgroup="Repair & Maintenance Vehicle Expense",
        amount_including_tax=amount, amt_before_gst=amount, voucher_total_amount=amount,
        **extra,
    )


def _bill(amount: float, name: str = "bill.pdf", **g):
    g.setdefault("document_date", "2026-11-26")
    return _ai_att(name, document_type="Non-GST Bill", merchant_name="A Supplier",
                   invoice_number="1", extracted_amount=amount, **g)


def _upi(amount: float, name: str = "upi.jpg", **g):
    return _ai_att(name, document_type="UPI Payment Screenshot", payment_method="UPI",
                   transaction_reference="1234567890", document_date="2026-11-26",
                   extracted_amount=amount, **g)


# ----------------------------------------------- one expense, several proofs


def test_an_invoice_and_its_upi_are_one_amount_not_two() -> None:
    """A 5,100 claim backed by an invoice, a UPI screenshot and the cash
    voucher signed for it was reported as 15,300 - three documents proving one
    expense, added together."""
    assert document_amount_for_display([5100.0, 5100.0, 5100.0], 5100.0, 1.0) == 5100.0
    assert document_amount_for_display([740.0, 740.0], 740.0, 1.0) == 740.0


def test_two_separate_bills_of_the_same_amount_still_add_up() -> None:
    """Collapsing equal amounts must not swallow a real second expense. What
    tells them apart is what the ERP claims."""
    assert document_amount_for_display([400.0, 400.0], 800.0, 1.0) == 800.0
    assert document_amount_for_display([3000.0, 2000.0], 5000.0, 1.0) == 5000.0


def test_a_single_document_is_reported_as_it_reads() -> None:
    assert document_amount_for_display([900.0], 600.0, 1.0) == 900.0
    assert document_amount_for_display([], 600.0, 1.0) is None


# --------------------------------------------------- a misread handwritten date


def test_a_handwritten_year_misread_is_not_a_backdated_document() -> None:
    """A handwritten "19 Dec 2026" whose 6 closes at the top reads as 2020,
    and the claim was disapproved for a document 2,194 days old."""
    assert _year_misread(date(2020, 12, 16), date(2026, 12, 19), 7) == date(2026, 12, 16)
    assert _filename_date("IMG-20261216-WA0001.jpg") == date(2026, 12, 16)
    assert _filename_date("WhatsApp Image 2026-12-19 at 8.51.28 AM.jpeg") == date(2026, 12, 19)
    assert _filename_date("scan.pdf") is None


def test_a_document_that_is_genuinely_old_is_still_old() -> None:
    """No year puts 14 November inside a week of 19 December, so nothing here
    is explained away."""
    assert _year_misread(date(2026, 11, 14), date(2026, 12, 19), 7) is None


def test_the_camera_date_settles_a_misread_year(tmp_path: Path) -> None:
    att = _bill(740.0, "IMG-20261216-WA0001.jpg", document_date="2020-12-16")
    line = _line(740.0, voucher_date="19-Dec-2026", submission_date="19-Dec-2026",
                 line_date="16-Dec-2026")
    rep = validate_voucher_line(line, _bundle(att), _rules(tmp_path), historical_claims=[])
    assert rep.date_verification.issues == []
    assert any("year looks misread" in u for u in rep.date_verification.uncertainties)


def test_without_a_camera_date_a_misread_year_goes_to_a_reviewer(tmp_path: Path) -> None:
    att = _bill(740.0, "scan.pdf", document_date="2020-12-16")
    line = _line(740.0, voucher_date="19-Dec-2026", submission_date="19-Dec-2026",
                 line_date="16-Dec-2026")
    rep = validate_voucher_line(line, _bundle(att), _rules(tmp_path), historical_claims=[])
    assert rep.date_verification.issues == []
    assert rep.date_verification.status == "SUSPECT"


# ------------------------------------------------- how many proofs, by size


def test_at_or_under_the_cash_limit_one_document_is_enough(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    for att in (_bill(1500.0), _upi(1500.0)):
        rep = validate_voucher_line(_line(1500.0), _bundle(att), rules, historical_claims=[])
        missing = [i for i in rep.supporting_doc_verification.issues if "issing" in i]
        assert missing == [], f"{att.gemini_data['document_type']}: {missing}"


def test_under_the_cash_limit_nothing_attached_is_still_a_failure(tmp_path: Path) -> None:
    att = _ai_att("blank.pdf", document_type="Other", extracted_amount=None)
    rep = validate_voucher_line(_line(1500.0), _bundle(att), _rules(tmp_path), historical_claims=[])
    assert any("any one of" in i for i in rep.supporting_doc_verification.issues)


def test_above_the_cash_limit_both_halves_are_required(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    rep = validate_voucher_line(_line(5000.0), _bundle(_bill(5000.0)), rules, historical_claims=[])
    assert any("payment" in i.lower() for i in rep.supporting_doc_verification.issues)

    rep = validate_voucher_line(_line(5000.0), _bundle(_upi(5000.0)), rules, historical_claims=[])
    assert any("bill" in i.lower() or "invoice" in i.lower()
               for i in rep.supporting_doc_verification.issues)


def test_above_the_cash_limit_both_halves_together_pass(tmp_path: Path) -> None:
    rep = validate_voucher_line(
        _line(5000.0), _bundle(_bill(5000.0), _upi(5000.0)), _rules(tmp_path), historical_claims=[])
    assert [i for i in rep.supporting_doc_verification.issues if "issing" in i] == []
    assert rep.amount_verification.issues == []


def test_a_payment_split_across_two_screenshots_still_covers_the_claim(tmp_path: Path) -> None:
    """3,000 by UPI and 2,000 by cash voucher against a 5,000 claim. How the
    employee splits the payment is their business; the total is what counts."""
    ev = _bundle(_bill(5000.0), _upi(3000.0, "upi1.jpg"), _upi(2000.0, "upi2.jpg"))
    rep = validate_voucher_line(_line(5000.0), ev, _rules(tmp_path), historical_claims=[])
    assert rep.amount_verification.issues == []
    assert [i for i in rep.supporting_doc_verification.issues if "account for" in i] == []


def test_a_payment_for_the_whole_claim_still_needs_bills_for_the_whole_claim(tmp_path: Path) -> None:
    """5,000 paid by UPI, 2,000 of bills behind it. The other 3,000 is
    unaccounted for."""
    ev = _bundle(_bill(2000.0), _upi(5000.0))
    rep = validate_voucher_line(_line(5000.0), ev, _rules(tmp_path), historical_claims=[])
    assert any("bill(s) attached account for INR 2,000.00" in i
               for i in rep.supporting_doc_verification.issues), rep.supporting_doc_verification


# ----------------------------------------------------------- O&M GPS photos


def test_an_om_project_claim_needs_a_gps_photo(tmp_path: Path) -> None:
    line = _line(1500.0, project_name="O&M EPC SWSM Mau")
    rep = validate_voucher_line(line, _bundle(_bill(1500.0)), _rules(tmp_path), historical_claims=[])
    assert any("GPS photo" in i for i in rep.supporting_doc_verification.issues)
    assert decide_voucher_line(rep).final_decision == "DISAPPROVE"


def test_an_om_project_claim_with_a_gps_photo_passes(tmp_path: Path) -> None:
    gps = _ai_att("site.jpg", document_type="GPS Photo", document_date="2026-11-26")
    line = _line(1500.0, project_name="O&M EPC SWSM Mau")
    rep = validate_voucher_line(line, _bundle(_bill(1500.0), gps), _rules(tmp_path), historical_claims=[])
    assert [i for i in rep.supporting_doc_verification.issues if "GPS" in i] == []


def test_a_non_om_project_is_not_asked_for_a_gps_photo(tmp_path: Path) -> None:
    line = _line(1500.0, project_name="EPC RUDSICO Bhinmal-Sewerage 2025-27")
    rep = validate_voucher_line(line, _bundle(_bill(1500.0)), _rules(tmp_path), historical_claims=[])
    assert [i for i in rep.supporting_doc_verification.issues if "GPS" in i] == []


def test_a_signed_cash_voucher_settles_a_small_claim(tmp_path: Path) -> None:
    """One of the four Accounts accept, and neither a bill nor a payment
    proof. A guest-house cleaning claim the master approves on exactly this
    was disapproved for having "none of them" attached."""
    cv = _ai_att("cash_voucher.jpg", document_type="Self Declaration / Cash Voucher",
                 document_date="2026-11-26", extracted_amount=1500.0,
                 satisfies_requirements=["Cash Voucher"])
    rep = validate_voucher_line(_line(1500.0), _bundle(cv), _rules(tmp_path), historical_claims=[])
    assert [i for i in rep.supporting_doc_verification.issues if "settles" in i] == []

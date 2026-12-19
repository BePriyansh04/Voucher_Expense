"""The updated expense master, zipped supportings, and transient network errors."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import pytest

import erp.erp_client as erp_client
from modules.archive_reader import extract_documents, is_archive
from modules.document_reader import SUPPORTED_EXTENSIONS
from modules.master_rules import (
    ANNEXURE_1_RULES,
    POLICY_VERSION,
    create_master_rules_workbook,
    SupportingRequirement,
    load_expense_rules,
    normalize_label,
    workbook_policy_version,
)

# --------------------------------------------------------------- the master


def test_every_expense_head_in_the_master_is_unique() -> None:
    """A repeated pair would mean one silently overriding the other."""
    keys = [(normalize_label(g), normalize_label(s)) for g, s, *_ in ANNEXURE_1_RULES]
    assert len(keys) == len(set(keys))


def test_heads_restored_by_the_updated_master_are_back() -> None:
    """These three existed, vanished in the previous sheet, and are back in this
    one. A head iERP still offers but the master has dropped sends every such
    voucher to a reviewer, so losing one is not harmless."""
    keys = {(normalize_label(g), normalize_label(s)) for g, s, *_ in ANNEXURE_1_RULES}
    for group, sub in [
        ("Food & Facility Expense", "Refreshment Expense"),
        ("Official Tour Expense", "Food & beverage Expense"),
        ("PMC Expense", "Insurance Expense"),
    ]:
        assert (normalize_label(group), normalize_label(sub)) in keys, f"{group} / {sub} is missing"


def test_a_wrapped_head_name_is_not_read_as_its_own_head() -> None:
    """The sheet has no merged cells: a head whose name wrapped onto a second
    row shows up as a separate typed-in cell. Read literally it becomes a head
    called "Renewal Charges", and the real one loses half its sub-heads."""
    heads = {g for g, *_ in ANNEXURE_1_RULES}
    for fragment in ["Renewal Charges", "& Accessories", "subscription Charge", "Charges"]:
        assert fragment not in heads, f"{fragment!r} is half a head name, not a head"
    assert "Software Subscription and Renewal Charges" in heads
    assert "Membership/Entrance and subscription Charge" in heads


def test_the_heads_accounts_added_are_present() -> None:
    """The point of the update. These heads did not exist before, so a voucher
    under one of them was rejected as not valid for its expense group."""
    keys = {(normalize_label(g), normalize_label(s)) for g, s, *_ in ANNEXURE_1_RULES}
    for group, sub in [
        ("Rent", "Guest house Rent"),
        ("Rent", "Office Rent"),
        ("FHTC connection expenses", "Material expenses - Inhouse"),
        ("FHTC connection expenses", "FHTC connection expensees"),
        ("PMC Expense", "Legal expenses"),
        ("Food & Facility Expense", "Food & Facility Expense"),
    ]:
        assert (normalize_label(group), normalize_label(sub)) in keys, f"{group} / {sub} is missing"


def test_a_head_that_names_nothing_anywhere_is_not_mandatory() -> None:
    """A head with neither a document nor an exception asks for nothing that
    can be checked. Demanding something would disapprove every such voucher
    for a requirement nobody wrote down; the honest answer is a reviewer.

    A head with no document but an exception that names them is a different
    case: the exception IS the requirement there, and it is enforced."""
    for group, sub, doc, mandatory, _p, _b, instructions in ANNEXURE_1_RULES:
        if not doc and not instructions.strip():
            assert mandatory is False, f"{group} / {sub} demands a document it does not name"


def test_a_head_whose_only_requirement_is_its_exception_still_has_one() -> None:
    """Legal expenses names no document in the requirement column and puts it
    under the exception instead. Read as "no document named" the head would
    ask for nothing at all."""
    from modules.master_rules import parse_exceptions

    rule = next(r for r in ANNEXURE_1_RULES if r[1] == "Legal expenses")
    assert not rule[2], "the requirement column is empty for this head"
    assert rule[3] is True, "so the exception has to carry the requirement"
    exceptions = parse_exceptions(rule[6])
    assert exceptions and exceptions[0].requires, rule[6]


def test_the_exception_wording_survives_into_the_rules() -> None:
    """The exceptions are the operative part for a reviewer - when a missing
    invoice is allowed and what must be there instead. Losing them would make
    the agent stricter than the policy."""
    by_sub = {normalize_label(s): instr for _g, s, _d, _m, _p, _b, instr in ANNEXURE_1_RULES}
    festival = by_sub[normalize_label("Festival Expense")]
    assert "2000" in festival and "GPS" in festival


def test_a_workbook_from_an_older_master_is_replaced(tmp_path: Path) -> None:
    """The file wins over the built-in rules, so a stale one left in place would
    keep judging vouchers by the previous master with nothing to show for it."""
    path = tmp_path / "Expense_Rules_Master.xlsx"
    create_master_rules_workbook(path)
    assert workbook_policy_version(path) == POLICY_VERSION

    import openpyxl

    wb = openpyxl.load_workbook(path)
    wb["Policy_Versions"].cell(row=2, column=1).value = "v1.0-Desire-Approved"
    wb.save(path)
    wb.close()

    create_master_rules_workbook(path)
    assert workbook_policy_version(path) == POLICY_VERSION
    assert (tmp_path / "Expense_Rules_Master_v1.0-Desire-Approved.xlsx").exists(), \
        "the old master must be kept, not deleted"


def test_a_current_workbook_is_left_alone(tmp_path: Path) -> None:
    """Finance edits this file. Rewriting it on every run would throw that away."""
    path = tmp_path / "Expense_Rules_Master.xlsx"
    create_master_rules_workbook(path)
    stamp = path.stat().st_mtime_ns
    create_master_rules_workbook(path)
    assert path.stat().st_mtime_ns == stamp


def test_the_rules_load_back_out_of_the_workbook(tmp_path: Path) -> None:
    path = tmp_path / "Expense_Rules_Master.xlsx"
    rules = load_expense_rules(create_master_rules_workbook(path))
    assert rules.policy_version == POLICY_VERSION
    assert len(rules.supporting_requirements) == len(ANNEXURE_1_RULES)
    assert (normalize_label("Rent"), normalize_label("Office Rent")) in rules.allowed_mappings


# ------------------------------------------------- supportings inside a zip


def _zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def test_a_zip_of_bills_becomes_one_document_each(tmp_path: Path) -> None:
    """The reported bug: bills sent as a zip were counted as no bills at all."""
    archive = _zip(tmp_path / "bills.zip", {
        "invoice.pdf": b"%PDF-1.4 x",
        "photos/upi screenshot.jpg": b"\xff\xd8\xff x",
    })
    found = extract_documents(archive, tmp_path / "out", SUPPORTED_EXTENSIONS)
    assert [m.name for m in found] == ["invoice.pdf", "photos/upi screenshot.jpg"]
    assert all(m.path.exists() and m.path.read_bytes() for m in found)


def test_phone_clutter_is_left_out(tmp_path: Path) -> None:
    archive = _zip(tmp_path / "a.zip", {
        "bill.pdf": b"%PDF x",
        "__MACOSX/._bill.pdf": b"junk",
        ".DS_Store": b"junk",
        "Thumbs.db": b"junk",
        "notes.txt": b"not evidence",
    })
    assert [m.name for m in extract_documents(archive, tmp_path / "o", SUPPORTED_EXTENSIONS)] == ["bill.pdf"]


def test_a_member_cannot_be_written_outside_its_folder(tmp_path: Path) -> None:
    """A zip can name a member "../../x". Extracting that where it asks would
    let an uploaded file overwrite anything this process can write."""
    archive = _zip(tmp_path / "evil.zip", {"../../escaped.pdf": b"%PDF x"})
    out = tmp_path / "out"
    found = extract_documents(archive, out, SUPPORTED_EXTENSIONS)
    assert len(found) == 1
    assert found[0].path.parent == out
    assert not (tmp_path.parent / "escaped.pdf").exists()


def test_a_broken_archive_is_no_worse_than_before(tmp_path: Path) -> None:
    """Returning nothing makes the caller keep the zip as it was, which is what
    it did before any of this existed."""
    bad = tmp_path / "bills.zip"
    bad.write_bytes(b"this is not a zip")
    assert extract_documents(bad, tmp_path / "o", SUPPORTED_EXTENSIONS) == []


def test_an_enormous_member_is_skipped(tmp_path: Path, monkeypatch) -> None:
    """A 512 MB host cannot unpack whatever someone happened to attach."""
    from modules import archive_reader

    monkeypatch.setattr(archive_reader, "MAX_MEMBER_BYTES", 10)
    archive = _zip(tmp_path / "a.zip", {"small.pdf": b"%PDF", "big.pdf": b"%PDF" * 100})
    assert [m.name for m in archive_reader.extract_documents(
        archive, tmp_path / "o", SUPPORTED_EXTENSIONS)] == ["small.pdf"]


def test_only_archives_are_treated_as_archives() -> None:
    assert is_archive("bills.zip") and is_archive("BILLS.ZIP")
    assert not is_archive("invoice.pdf") and not is_archive("zipper.jpg")


# ------------------------------------------- the network, not the voucher


@pytest.mark.parametrize("message", [
    "Page.goto: net::ERR_NAME_NOT_RESOLVED at https://ierp.desireenergy.in/...",
    "net::ERR_CONNECTION_RESET",
    "net::ERR_INTERNET_DISCONNECTED",
])
def test_a_network_blink_is_recognised(message) -> None:
    assert erp_client.is_transient_network_error(RuntimeError(message)) is True


@pytest.mark.parametrize("message", [
    "Target page, context or browser has been closed",   # Stop was pressed
    "Timeout 120000ms exceeded.",                        # iERP is slow, not absent
    "iERP rejected the login: Invalid Password",
])
def test_everything_else_is_not(message) -> None:
    assert erp_client.is_transient_network_error(RuntimeError(message)) is False


def test_a_voucher_is_retried_through_a_dns_failure(monkeypatch) -> None:
    """The reported bug: one DNS hiccup sent a voucher to SUSPECT for a human to
    look at, when nothing was wrong with it."""
    monkeypatch.setattr(erp_client, "TRANSIENT_RETRY_WAITS", (0.0, 0.0, 0.0))
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED at https://ierp...")
        return "the voucher"

    said = []
    assert erp_client.retry_on_network_error("V1", flaky, on_retry=said.append) == "the voucher"
    assert attempts["n"] == 3
    assert said, "the run log must say it is retrying, not go quiet"


def test_a_real_failure_is_not_retried(monkeypatch) -> None:
    """Retrying a voucher iERP genuinely cannot show wastes minutes and still
    ends in the same place."""
    monkeypatch.setattr(erp_client, "TRANSIENT_RETRY_WAITS", (0.0,))
    attempts = {"n": 0}

    def broken():
        attempts["n"] += 1
        raise ValueError("Voucher not found")

    with pytest.raises(ValueError):
        erp_client.retry_on_network_error("V2", broken)
    assert attempts["n"] == 1


def test_a_stopped_run_is_not_retried(monkeypatch) -> None:
    """Stop kills the browser. Retrying would sit there waiting for a browser
    that is never coming back."""
    monkeypatch.setattr(erp_client, "TRANSIENT_RETRY_WAITS", (0.0, 0.0))
    attempts = {"n": 0}

    def killed():
        attempts["n"] += 1
        raise RuntimeError("Target page, context or browser has been closed")

    with pytest.raises(RuntimeError):
        erp_client.retry_on_network_error("V3", killed)
    assert attempts["n"] == 1


def test_a_network_that_never_comes_back_still_gives_up(monkeypatch) -> None:
    monkeypatch.setattr(erp_client, "TRANSIENT_RETRY_WAITS", (0.0, 0.0, 0.0))
    attempts = {"n": 0}

    def always_down():
        attempts["n"] += 1
        raise RuntimeError("net::ERR_NAME_NOT_RESOLVED")

    with pytest.raises(RuntimeError):
        erp_client.retry_on_network_error("V4", always_down)
    assert attempts["n"] == 4, "three retries after the first try, then it is reported"


def test_a_head_with_no_document_named_goes_to_a_reviewer(tmp_path: Path) -> None:
    """Not APPROVE. Three heads name no supporting document, and passing a
    voucher with no evidence because nobody wrote the requirement down would be
    the agent inventing a policy."""
    from modules.ai_verifier import VoucherEvidenceBundle
    from modules.data_processor import NormalizedVoucherLine
    from modules.decision_engine import decide_voucher_line
    from modules.voucher_validator import validate_voucher_line

    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    line = NormalizedVoucherLine(
        voucher_id="v1", line_no=1, voucher_no="GPV/1/26-27", employee_id="2154",
        employee_name="Test Person", project_name="Jaipur HO", voucher_date="01-Dec-2026",
        submission_date="01-Dec-2026", line_date="01-Dec-2026",
        expense_group="Rent", expense_subgroup="Godown Rent",
        amt_before_gst=5000.0, cgst_per=0, sgst_per=0, igst_per=0,
        cgst_amt=0, sgst_amt=0, igst_amt=0,
        amount_including_tax=5000.0, voucher_total_amount=5000.0,
        payment_status="Paid", erp_workflow_status="Prepared", remarks="",
        supporting_doc_submitted="No", erp_updated_on="01-Dec-2026",
    )
    report = validate_voucher_line(
        line, VoucherEvidenceBundle(voucher_id="v1", voucher_no="GPV/1/26-27", attachments=[]),
        rules, [])
    assert decide_voucher_line(report).final_decision == "SUSPECT"
    assert "names no supporting document" in " ".join(report.supporting_doc_verification.uncertainties)


# ------------------------------------- iERP's spelling against the master's


def test_a_typo_in_ierps_own_dropdown_still_finds_its_head(tmp_path: Path) -> None:
    """iERP offers "Transporation Freight & Cartage". The master spells it
    correctly. Read as two different heads, an ordinary voucher is reported as
    using a subgroup that does not exist."""
    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    from modules.master_rules import resolve_pair

    found = resolve_pair("Transporation Freight & Cartage", "Transporation Freight & Cartage",
                         rules.allowed_mappings)
    assert found == (normalize_label("Transportation Freight & Cartage"),
                     normalize_label("Transportation Freight & Cartage"))


def test_etc_and_plurals_do_not_split_a_head(tmp_path: Path) -> None:
    """Real iERP values: "Food & Facility Expenses" / "Utensil, Gas, Crockery,
    Cooking etc. Exp." against the master's "& etc. Expense"."""
    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    from modules.master_rules import resolve_pair

    assert resolve_pair("Food & Facility Expenses", "Utensil, Gas, Crockery, Cooking etc. Exp.",
                        rules.allowed_mappings) is not None


def test_two_genuinely_different_heads_are_never_merged(tmp_path: Path) -> None:
    """The whole point of a high cutoff. Joining unrelated heads would apply one
    head's document rules to another's voucher."""
    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    from modules.master_rules import resolve_pair

    assert resolve_pair("Totally Made Up Group", "Nonsense Subgroup", rules.allowed_mappings) is None
    assert resolve_pair("Rent", "Office Rent", rules.allowed_mappings) == (
        normalize_label("Rent"), normalize_label("Office Rent"))


def test_a_head_the_master_has_never_heard_of_is_suspect_not_disapprove(tmp_path: Path) -> None:
    """iERP offered the head and somebody picked it from a list. The agent
    cannot tell a wrong choice from a master that has not caught up, and
    disapproving would assert a rule nobody has written."""
    from modules.ai_verifier import VoucherEvidenceBundle
    from modules.data_processor import NormalizedVoucherLine
    from modules.decision_engine import decide_voucher_line
    from modules.voucher_validator import validate_voucher_line

    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    line = NormalizedVoucherLine(
        voucher_id="v1", line_no=1, voucher_no="GPV/1/26-27", employee_id="2154",
        employee_name="Test Person", project_name="Jaipur HO", voucher_date="01-Dec-2026",
        submission_date="01-Dec-2026", line_date="01-Dec-2026",
        expense_group="Food & Facility Expense", expense_subgroup="Pet Grooming Allowance",
        amt_before_gst=300.0, cgst_per=0, sgst_per=0, igst_per=0,
        cgst_amt=0, sgst_amt=0, igst_amt=0,
        amount_including_tax=300.0, voucher_total_amount=300.0,
        payment_status="Paid", erp_workflow_status="Prepared", remarks="",
        supporting_doc_submitted="No", erp_updated_on="01-Dec-2026",
    )
    report = validate_voucher_line(
        line, VoucherEvidenceBundle(voucher_id="v1", voucher_no="GPV/1/26-27", attachments=[]),
        rules, [])
    assert report.expense_subgroup_verification.status == "SUSPECT"
    assert decide_voucher_line(report).final_decision == "SUSPECT"


def test_a_head_used_under_the_wrong_group_is_still_disapproved(tmp_path: Path) -> None:
    """The agent CAN tell this one: the head exists, just not here. Letting it
    pass as "the master may be out of date" would lose a real finding."""
    from modules.ai_verifier import VoucherEvidenceBundle
    from modules.data_processor import NormalizedVoucherLine
    from modules.voucher_validator import validate_voucher_line

    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    line = NormalizedVoucherLine(
        voucher_id="v1", line_no=1, voucher_no="GPV/1/26-27", employee_id="2154",
        employee_name="Test Person", project_name="Jaipur HO", voucher_date="01-Dec-2026",
        submission_date="01-Dec-2026", line_date="01-Dec-2026",
        expense_group="Power & Fuel Expense", expense_subgroup="Birthday celebrations Expense",
        amt_before_gst=300.0, cgst_per=0, sgst_per=0, igst_per=0,
        cgst_amt=0, sgst_amt=0, igst_amt=0,
        amount_including_tax=300.0, voucher_total_amount=300.0,
        payment_status="Paid", erp_workflow_status="Prepared", remarks="",
        supporting_doc_submitted="No", erp_updated_on="01-Dec-2026",
    )
    report = validate_voucher_line(
        line, VoucherEvidenceBundle(voucher_id="v1", voucher_no="GPV/1/26-27", attachments=[]),
        rules, [])
    assert report.expense_subgroup_verification.status == "FAIL"
    assert "Staff Welfare" in " ".join(report.expense_subgroup_verification.issues)


def test_a_typo_in_the_group_name_does_not_disapprove_the_voucher(tmp_path: Path) -> None:
    """iERP's dropdown offers "Transporation Freight & Cartage" - the head with
    a letter missing. A live run disapproved 19 lines over that spelling."""
    from modules.master_rules import resolve_group

    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    assert resolve_group("Transporation Freight & Cartage", rules.allowed_groups) == \
        normalize_label("Transportation Freight & Cartage")
    assert resolve_group("Repair & Maintenance-Others", rules.allowed_groups) == \
        normalize_label("Repair & Maintenance Other")


def test_an_invented_group_is_still_rejected(tmp_path: Path) -> None:
    """The cutoff has to stay high enough that a head nobody recognises is not
    quietly matched to the nearest real one."""
    from modules.master_rules import resolve_group

    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    assert resolve_group("Completely Invented Head", rules.allowed_groups) is None


def test_a_head_spread_over_many_rows_stays_one_head() -> None:
    """A head with several documents and exceptions fills a row per document -
    "Transportation Freight & Cartage" takes twelve. Those are one head with
    twelve lines, not twelve heads, and must collapse into a single rule
    carrying every one of its documents."""
    keys = [(normalize_label(g), normalize_label(s)) for g, s, *_ in ANNEXURE_1_RULES]
    assert len(keys) == len(set(keys)), "a head pair is listed twice"

    rule = next(r for r in ANNEXURE_1_RULES if r[1] == "Transportation Freight & Cartage")
    documents = f"{rule[2]} {rule[6]}"
    for from_its_own_rows in ["Purchase Invoice", "GPS Photo", "Cash Voucher", "UPI",
                              "Approval from TL/HOD", "Exception"]:
        assert from_its_own_rows in documents, f"{from_its_own_rows} was dropped"


# ---------------------------------------------- what Expense_Master revised


def test_the_master_no_longer_demands_a_gst_number() -> None:
    """Several heads used to read "Invoice (Company Name & GST No)". This master
    drops the GST number everywhere. A cash bill from an unregistered shop is
    now ordinary, so nothing may fail a voucher for lacking one."""
    for group, sub, doc, mandatory, pay, bill, instructions in ANNEXURE_1_RULES:
        assert "gst no" not in f"{doc} {instructions}".lower(), f"{group} / {sub} still names a GST number"


def test_payment_proof_was_renamed_to_upi_without_losing_the_check() -> None:
    """The master now writes UPI where it used to write Payment Proof. That is
    a change of wording, not of policy: the same heads must still require proof
    of payment, or 49 heads would quietly stop asking for any."""
    # 38, not the 49 counted before the sheet was restructured. The drop is a
    # fix, not a loss: the old reading ran its search over the exception text
    # as well, so a head whose exception merely mentioned UPI was made to
    # demand a payment proof up front that the requirement column never asked
    # for - Water Expense ("Invoice"), Tyre Replace ("Policy copy"), Courier
    # ("Invoice with Company Name") and eight others. The exception still
    # applies where it is meant to; it no longer creates the requirement it
    # exists to relax.
    requiring = [(g, s) for g, s, d, m, p, b, i in ANNEXURE_1_RULES if p]
    assert len(requiring) == 38, f"{len(requiring)} heads require payment proof, expected 38"
    for group, sub in requiring:
        rule = next(r for r in ANNEXURE_1_RULES if (r[0], r[1]) == (group, sub))
        assert re.search(r"\bupi\b|payment", rule[2], re.I), \
            f"{group} / {sub} requires payment proof but its documents do not name one"

    # Searched over the requirement column alone. Searching the exception text
    # too is what produced the 49: an exception that says a UPI will do INSTEAD
    # of the invoice is not the head asking for a UPI.
    names_upi = [(g, s, pay) for g, s, doc, m, pay, b, instr in ANNEXURE_1_RULES
                 if re.search(r"\bupi\b", doc, re.I)]
    assert names_upi, "no head names UPI; the rename was not picked up"
    assert [(g, s) for g, s, pay in names_upi if not pay] == [], \
        "a head names UPI but is not marked as requiring payment proof"


def test_a_bank_transfer_still_counts_as_payment_though_the_master_says_upi() -> None:
    """The master names one payment method; employees use several. Reading "UPI"
    as UPI-only would disapprove a voucher paid by NEFT with the receipt
    attached - a rule nobody wrote."""
    from modules.ai_verifier import AnalyzedAttachment
    from modules.voucher_validator import _is_payment_proof_doc

    def att(**gemini) -> AnalyzedAttachment:
        return AnalyzedAttachment(attachment_no="1", original_filename="p.pdf",
                                  local_path=None, file_extension=".pdf", sha256_hash="x",
                                  is_supported=True, is_readable=True, gemini_data=gemini)

    for method in ["bank transfer", "neft", "rtgs", "imps", "card"]:
        assert _is_payment_proof_doc(att(document_type="payment receipt",
                                         payment_method=method,
                                         transaction_reference="REF123")), method
    assert not _is_payment_proof_doc(att(document_type="tax invoice", payment_method=""))


# ------------------------------------- the master's exceptions as decisions


def test_an_internet_bill_receipt_is_not_disapproved_for_a_missing_upi(tmp_path: Path) -> None:
    """Taken from a live voucher. A telecom receipt showing a successful UPI
    payment, with no transaction reference printed on it, was reported as
    "Missing mandatory digital payment proof / UPI screenshot" - and the
    master's own exception for this head says the invoice is enough when UPI
    is not there."""
    from modules.ai_verifier import AnalyzedAttachment, VoucherEvidenceBundle
    from modules.data_processor import NormalizedVoucherLine
    from modules.decision_engine import decide_voucher_line
    from modules.voucher_validator import validate_voucher_line

    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    line = NormalizedVoucherLine(
        voucher_id="v1", line_no=1, voucher_no="GPV/1/26-27", employee_id="1000",
        employee_name="Test Person", project_name="Test Project",
        voucher_date="19-Dec-2026", submission_date="19-Dec-2026", line_date="14-Dec-2026",
        expense_group="Telephone & Mobile Expenses", expense_subgroup="Internet bill",
        amt_before_gst=1179.0, cgst_per=0, sgst_per=0, igst_per=0,
        cgst_amt=0, sgst_amt=0, igst_amt=0,
        amount_including_tax=1179.0, voucher_total_amount=1179.0,
        payment_status="Pending / Unknown", erp_workflow_status="Open", remarks="",
        supporting_doc_submitted="Yes", erp_updated_on="19-Dec-2026",
    )
    receipt = AnalyzedAttachment(
        attachment_no="1", original_filename="payment_screenshot.jpg",
        local_path=None, file_extension=".jpg", sha256_hash="h", is_supported=True,
        is_readable=True, gemini_status="SUCCESS", gemini_model="m",
        gemini_data={
            "document_type": "Receipt", "merchant_name": "A Telecom Operator",
            "bill_invoice_number": "INV-1", "document_date": "2026-12-14",
            "extracted_amount": 1179.0, "payment_method": "UPI",
            "payment_status": "Successful", "readability": "Clear",
            "extraction_confidence": 1.0, "satisfies_requirements": ["UPI"],
            "relevance_to_claim": "Relevant", "uncertainties": [],
        },
    )
    report = validate_voucher_line(
        line, VoucherEvidenceBundle(voucher_id="v1", voucher_no="GPV/1/26-27",
                                    attachments=[receipt]), rules, [])
    issues = report.supporting_doc_verification.issues
    assert not any("payment proof" in i.lower() for i in issues), issues
    assert decide_voucher_line(report).final_decision != "DISAPPROVE", report.supporting_doc_verification


def test_an_exception_only_helps_when_what_it_names_is_attached(tmp_path: Path) -> None:
    """The exception is a rule, not a blanket pardon: Internet Bill can be
    approved on the invoice when UPI is missing, but a voucher with nothing
    attached at all has neither."""
    from modules.ai_verifier import VoucherEvidenceBundle
    from modules.data_processor import NormalizedVoucherLine
    from modules.voucher_validator import validate_voucher_line

    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    line = NormalizedVoucherLine(
        voucher_id="v2", line_no=1, voucher_no="GPV/2/26-27", employee_id="1516",
        employee_name="Test", project_name="P", voucher_date="19-Dec-2026",
        submission_date="19-Dec-2026", line_date="19-Dec-2026",
        expense_group="Telephone & Mobile Expense", expense_subgroup="Internet Bill",
        amt_before_gst=1179.0, cgst_per=0, sgst_per=0, igst_per=0,
        cgst_amt=0, sgst_amt=0, igst_amt=0,
        amount_including_tax=1179.0, voucher_total_amount=1179.0,
        payment_status="Paid", erp_workflow_status="Open", remarks="",
        supporting_doc_submitted="No", erp_updated_on="19-Dec-2026",
    )
    report = validate_voucher_line(
        line, VoucherEvidenceBundle(voucher_id="v2", voucher_no="GPV/2/26-27", attachments=[]),
        rules, [])
    assert report.supporting_doc_verification.status == "FAIL"


def test_an_amount_condition_on_an_exception_is_honoured(tmp_path: Path) -> None:
    """"Exception-1 If Invoice are not available than approval on the basis of
    amount not more than Rs.2000" is only an exception below Rs 2,000. Reading
    the documents and ignoring the money would approve the claims the
    condition exists to exclude."""
    from modules.master_rules import parse_exceptions

    rules = load_expense_rules(create_master_rules_workbook(tmp_path / "m.xlsx"))
    req = rules.supporting_requirements[(normalize_label("Repair & Maintenance Vehicle"),
                                         normalize_label("Tyre & Accessories Replacement Exp."))]
    capped = [e for e in parse_exceptions(req.additional_instructions) if e.max_amount == 2000.0]
    assert capped, parse_exceptions(req.additional_instructions)
    assert capped[0].applies_to_amount(1500.0)
    assert not capped[0].applies_to_amount(2500.0)


#: Exception sentences in the master that name no document at all, so there is
#: nothing to approve on and nothing to parse. Both look like the sheet rather
#: than the reader: one trails off mid-sentence, the other is a stray joining
#: word. Listed by name so that a NEW unreadable exception still fails below
#: instead of being quietly ignored.
#: The restructured sheet fixed PMC Expense / Legal expenses, whose sentence
#: used to trail off at "Suppoting required for Approval -" and now carries
#: its documents, and dropped the stray "OR" under FHTC connection expenses.
#: Nothing is left here, which is the point: the set is kept so a future sheet
#: with an unreadable exception has somewhere to be recorded deliberately
#: rather than being skipped in silence.
EXCEPTIONS_THAT_NAME_NO_DOCUMENT: set[tuple[str, str]] = set()


def test_every_exception_in_the_master_parses_into_a_rule() -> None:
    """A sentence nobody can read into documents is a rule the agent ignores
    while the sheet says it applies. If one stops parsing - new wording, a
    document kind not in the list - this is where it shows."""
    from modules.master_rules import parse_exceptions

    unreadable = []
    for group, sub, doc, m, pay, bill, instructions in ANNEXURE_1_RULES:
        text = (instructions or "").strip()
        if not text or (group, sub) in EXCEPTIONS_THAT_NAME_NO_DOCUMENT:
            continue
        if not parse_exceptions(text):
            unreadable.append(f"{group} / {sub}: {text[:70]}")
    assert not unreadable, unreadable


def test_the_known_empty_exceptions_are_still_the_only_empty_ones() -> None:
    """The flip side: if Accounts fills one in, this fails and the name comes
    off the list rather than the new wording being skipped."""
    from modules.master_rules import parse_exceptions

    for group, sub in EXCEPTIONS_THAT_NAME_NO_DOCUMENT:
        rule = next(r for r in ANNEXURE_1_RULES if r[0] == group and r[1] == sub)
        assert not parse_exceptions(rule[6]), f"{group} / {sub} now names a document"


# -------------------------------- how the restructured sheet is to be read


def test_a_bullet_is_a_thing_required_and_a_slash_is_a_choice() -> None:
    """Water Expense reads "| Cash payment voucher/UPI | GPS photo": a payment
    AND a photo, the payment satisfied either way. Flattened into one list it
    would approve a claim that brought only the photo, which is the opposite
    of what the sheet says."""
    from modules.master_rules import parse_exceptions

    rule = next(r for r in ANNEXURE_1_RULES if r[1] == "Water Expense")
    exc = parse_exceptions(rule[6])[0]
    assert [sorted(group) for group in exc.requires] == [["cash_voucher", "upi"], ["gps_photo"]]

    assert exc.satisfied_by({"cash_voucher", "gps_photo"})
    assert exc.satisfied_by({"upi", "gps_photo"})
    assert not exc.satisfied_by({"gps_photo"}), "a photo alone is not the exception"
    assert not exc.satisfied_by({"cash_voucher"}), "a voucher alone is not the exception"


def test_the_document_an_exception_excuses_cannot_satisfy_it() -> None:
    """The sheet names the missing document in the condition - "If invoice are
    not available ... | Invoice". Counting that mention would let the exception
    be met by the very thing it exists to excuse."""
    from modules.master_rules import parse_exceptions

    rule = next(r for r in ANNEXURE_1_RULES if r[1] == "Tools & Equipment")
    exc = parse_exceptions(rule[6])[0]
    assert not exc.satisfied_by({"upi"}, missing="upi")


def test_every_exception_still_names_at_least_one_document() -> None:
    """The restructured sheet puts the exception's documents in bullets, so a
    sentence that parses to nothing now means a blank cell rather than
    wording the reader cannot follow."""
    from modules.master_rules import parse_exceptions

    for group, sub, doc, m, pay, bill, instructions in ANNEXURE_1_RULES:
        if instructions.strip():
            assert parse_exceptions(instructions), f"{group} / {sub}: {instructions[:70]}"


def test_a_documents_own_details_are_not_asked_for_as_documents() -> None:
    """"Cash Voucher with full details - Name, Sign, Contact No." is one
    document and a list of what it must show. Split on every comma it becomes
    four, and a live run asked a reviewer for a document called "Contact No."."""
    from modules.master_rules import requirement_components

    rule = next(r for r in ANNEXURE_1_RULES if r[1] == "Wages & labour hiring charge")
    req = SupportingRequirement(
        expense_group=rule[0], expense_subgroup=rule[1], required_document_type=rule[2],
        mandatory=rule[3], payment_proof_required=rule[4], bill_required=rule[5],
        additional_instructions=rule[6])
    for component in requirement_components(req, 5000):
        assert re.search(r"upi|invoice|bill|voucher|photo|copy|slip|approval|book|form|memo|"
                         r"challan|ticket|statement|details|receipt|fastag", component, re.I), \
            f"{component!r} is a detail of a document, not a document"

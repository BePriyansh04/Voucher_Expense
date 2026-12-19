"""Deterministic company policy validation engine for Desire Energy vouchers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
import re
from typing import Any

from modules.ai_verifier import AnalyzedAttachment, VoucherEvidenceBundle
from modules.data_processor import NormalizedVoucherLine
from modules.duplicate_detector import check_duplicates
from modules.tour_checks import check_tada
from modules.master_rules import (
    ExpenseRules,
    SupportingRequirement,
    normalize_label,
    requirement_components,
    resolve_group,
    resolve_pair,
)


@dataclass
class CategoryCheck:
    """Validation result for a single category (A-I)."""

    status: str  # PASS, FAIL, SUSPECT, or N/A (check does not apply to this voucher kind)
    issues: list[str] = field(default_factory=list)
    uncertainties: list[str] = field(default_factory=list)
    # Things worth telling a reviewer that are not a problem with the voucher -
    # chiefly why a requirement was lifted. Never affects the status.
    notes: list[str] = field(default_factory=list)


@dataclass
class ValidationReport:
    """Deterministic validation results (checks A-I) for one voucher line item."""

    employee_verification: CategoryCheck
    project_verification: CategoryCheck
    expense_group_verification: CategoryCheck
    expense_subgroup_verification: CategoryCheck
    date_verification: CategoryCheck
    amount_verification: CategoryCheck
    supporting_doc_verification: CategoryCheck
    duplicate_verification: CategoryCheck
    # I. TA/DA Policy - tour vouchers only; "N/A" for cash payment lines.
    tada_verification: CategoryCheck = field(default_factory=lambda: CategoryCheck(status="N/A"))

    def all_checks(self) -> dict[str, CategoryCheck]:
        return {
            "employee_verification": self.employee_verification,
            "project_verification": self.project_verification,
            "expense_group_verification": self.expense_group_verification,
            "expense_subgroup_verification": self.expense_subgroup_verification,
            "date_verification": self.date_verification,
            "amount_verification": self.amount_verification,
            "supporting_doc_verification": self.supporting_doc_verification,
            "duplicate_verification": self.duplicate_verification,
            "tada_verification": self.tada_verification,
        }


def parse_flexible_date(raw: str | None) -> datetime | None:
    """Parse common ERP and ISO date strings into a datetime object."""
    if not raw:
        return None
    text = raw.strip()
    for fmt in (
        "%Y-%m-%d",
        "%d-%b-%Y",
        "%d %b %Y",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%Y/%m/%d",
        "%d-%m-%Y %H:%M:%S",
        "%d %b %Y %I:%M %p",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _is_bill_or_invoice_doc(doc_type: str) -> bool:
    dt = (doc_type or "").lower()
    return any(
        tok in dt
        for tok in ("invoice", "bill", "cash memo", "receipt", "policy", "challan", "e-way", "agreement")
    )


def _is_payment_proof_doc(att: AnalyzedAttachment) -> bool:
    g = att.gemini_data or {}
    dt = (g.get("document_type") or "").lower()
    pm = (g.get("payment_method") or "").lower()
    ref = (g.get("transaction_reference") or "").strip()
    if any(tok in dt for tok in ("upi", "payment", "bank", "fastag")):
        return True
    if pm in {"upi", "bank transfer", "neft", "rtgs", "imps", "card", "credit card", "debit card"}:
        # A reference number is the usual proof, but a payment receipt that
        # states the method and that the payment succeeded is one too. A
        # telecom bill receipt showing a successful UPI payment was being
        # reported as a missing payment proof because no UTR could be read
        # off it.
        if ref or (g.get("payment_status") or "").lower() in {"successful", "success", "paid", "completed"}:
            return True
    return False


def _document_kinds(att: AnalyzedAttachment) -> set[str]:
    """Which of the master's document kinds this one attachment is.

    Read from what Gemini says the document is, plus the requirements it says
    the document meets - a reader that ticks "UPI" has seen a payment, whether
    or not it could also find a transaction reference.
    """
    g = att.gemini_data or {}
    dt = (g.get("document_type") or "").lower()
    # "Invoice & UPI" is one tick naming two documents. Split it, or a bill
    # that ticks the pair counts as the payment half as well.
    parts = [normalize_label(part)
             for c in (g.get("satisfies_requirements") or [])
             for part in re.split(r"&|\+|,", str(c))]
    single = " ".join(part for part in parts if part)
    hay = f"{dt} {single}"
    kinds: set[str] = set()

    if _is_bill_or_invoice_doc(dt) or re.search(r"invoice|\bbill\b|receipt|cash memo", hay):
        kinds.add("invoice")
    if _is_payment_proof_doc(att) or re.search(r"\bupi\b|payment proof|payment screenshot", hay):
        kinds.add("upi")
    if _is_self_declaration_doc(att) or re.search(r"cash voucher|cash memo|self declaration", hay):
        kinds.add("cash_voucher")
    if g.get("has_gps_overlay") or "gps" in hay:
        kinds.add("gps_photo")
    if re.search(r"challan|e-?way|\blr\b", hay):
        kinds.add("challan")
    if re.search(r"approval|approved by", hay):
        kinds.add("approval")
    if re.search(r"excel|spread ?sheet", hay):
        kinds.add("excel_sheet")
    if "courier" in hay:
        kinds.add("courier_slip")
    if "ticket" in hay:
        kinds.add("ticket")
    if "agreement" in hay:
        kinds.add("agreement")
    if "policy" in hay:
        kinds.add("policy_copy")
    if re.search(r"fastag|statement|log ?book", hay):
        kinds.add("statement")
    return kinds


def _exception_that_covers(
    req: Any, amount: float, present: set[str], missing: str,
) -> Any:
    """The master exception, if any, that approves this claim without `missing`.

    An exception only helps when something it names is actually attached. The
    document the exception excuses may itself be in its list - the sheet
    repeats it in the condition - but that one is missing by definition, so it
    cannot be what satisfies the exception.
    """
    from modules.master_rules import parse_exceptions

    for exc in parse_exceptions(getattr(req, "additional_instructions", "") or ""):
        if not exc.applies_to_amount(amount):
            continue
        if exc.satisfied_by(present, missing):
            return exc
    return None


def _is_self_declaration_doc(att: AnalyzedAttachment) -> bool:
    g = att.gemini_data or {}
    dt = (g.get("document_type") or "").lower()
    return bool(g.get("has_self_declaration_details")) or "self declaration" in dt or "cash voucher" in dt


def _att_is_bill(att: AnalyzedAttachment, allow_req_ticks: bool = False) -> bool:
    g = att.gemini_data or {}
    if _is_bill_or_invoice_doc(g.get("document_type") or ""):
        return True
    if allow_req_ticks:
        ticks = " ".join(normalize_label(c) for c in (g.get("satisfies_requirements") or []))
        if any(w in ticks for w in ("invoice", "ticket", "bill", "receipt", "booking", "voucher")):
            return True
    return False


def _att_is_payment(att: AnalyzedAttachment, allow_req_ticks: bool = False) -> bool:
    if _is_payment_proof_doc(att):
        return True
    if allow_req_ticks:
        g = att.gemini_data or {}
        ticks = " ".join(normalize_label(c) for c in (g.get("satisfies_requirements") or []))
        if "payment proof" in ticks or "upi" in ticks:
            return True
    return False


def _attachment_tour_components(att: AnalyzedAttachment) -> set[str]:
    """Infer which Tour Expense component(s) an attachment belongs to."""
    g = att.gemini_data or {}
    ticks = " | ".join(normalize_label(c) for c in (g.get("satisfies_requirements") or []))
    text = " ".join(
        str(g.get(k) or "")
        for k in ("document_type", "merchant_name", "purchased_items_summary", "relevance_note", "approval_evidence")
    ) + f" {att.original_filename}"
    low = text.lower()

    tags: set[str] = set()
    if "food bill" in ticks or re.search(
        r"\b(restaurant|cafe|dhaba|hotel.*food|bhojanalaya|sweet|bakery|pizza|sandwich|biryani|meal|lunch|dinner|breakfast|food|tea|coffee|zomato|swiggy)\b",
        low,
    ):
        if not re.search(r"\b(uber|ola|rapido|meru|cab|taxi|flight|indigo|train|irctc|lodging|room stay)\b", low):
            tags.add("food")
    if "hotel invoice" in ticks or re.search(r"\b(lodging|room|guest house|oyo|airbnb|check-in|checkout|night stay|hotel stay|tariffs?)\b", low):
        tags.add("lodging")
    if "travel ticket" in ticks or "booking invoice" in ticks or re.search(
        r"\b(cab|taxi|uber|ola|rapido|meru|flight|air india|indigo|spicejet|vistara|akasa|train|irctc|railway|bus|volvo|ticket|pnr|ride)\b",
        low,
    ):
        tags.add("public_fare")
    if "upi payment proof" in ticks or re.search(r"\b(auto|rickshaw|e-rickshaw|tuk)\b", low):
        tags.add("auto")
    if "hod approval" in ticks or "personal vehicle" in ticks or re.search(r"\b(petrol|diesel|fuel|odometer|km reading)\b", low):
        tags.add("personal_vehicle")
    if "bill receipt" in ticks or re.search(r"\b(toll|fastag|parking)\b", low):
        tags.add("other")
    if "cash voucher" in ticks:
        if re.search(r"\b(food|meal)\b", low):
            tags.add("food")
        if re.search(r"\b(auto)\b", low):
            tags.add("auto")
    return tags


def _select_line_attachments(
    line: NormalizedVoucherLine,
    evidence: VoucherEvidenceBundle,
    voucher_line_count: int,
) -> tuple[list[AnalyzedAttachment], bool]:
    """Return (attachments relevant to this line, scoped_mode_active).

    On multi-line Tour Expense vouchers, scope attachments to the line's component
    (plus untagged payment proofs) so multiple Food bills add up for Food while
    a Cab line cannot falsely pass using a Food bill.
    """
    if getattr(line, "voucher_kind", "") != "Tour Expense" or voucher_line_count <= 1:
        return evidence.attachments, False

    comp = (getattr(line, "tour", None) or {}).get("component", "")
    comp_key = "auto" if comp in ("auto_cash", "auto_upi") else comp
    if not comp_key or comp_key in ("daily_allowance", "unknown"):
        return evidence.attachments, False

    tagged_per_att = [(att, _attachment_tour_components(att)) for att in evidence.attachments]
    if not any(tags for _, tags in tagged_per_att):
        return evidence.attachments, False

    matched: list[AnalyzedAttachment] = []
    for att, tags in tagged_per_att:
        if comp_key in tags:
            matched.append(att)
        elif not tags and _att_is_payment(att, allow_req_ticks=True):
            matched.append(att)

    return matched, True


def _deduped_bill_and_pay_amounts(
    bill_amounts: list[float],
    pay_amounts: list[float],
    all_amounts: list[float],
    tol: float,
) -> list[float]:
    """Avoid double-counting when a bill and its matching payment screenshot show the same amount."""
    if not bill_amounts or not pay_amounts:
        return all_amounts
    remaining_bills = list(bill_amounts)
    deduped = list(bill_amounts)
    for p in pay_amounts:
        idx = next((i for i, b in enumerate(remaining_bills) if abs(b - p) <= tol), None)
        if idx is not None:
            remaining_bills.pop(idx)
        else:
            deduped.append(p)
    # Include any amounts that were neither bill nor payment
    return deduped


def document_amount_for_display(amounts: list[float], claimed: float, tol: float) -> float | None:
    """One figure for the report's Extracted Amount, not a running total.

    An invoice, its UPI screenshot and the cash voucher signed for it are three
    documents proving ONE expense, and they all carry the same amount. Added
    up, a claim of INR 5,100 was reported as INR 15,300 and read as a mismatch
    by anyone scanning the column.

    Equal amounts are collapsed to one - unless collapsing moves the total
    further from what the ERP claims, which is what two genuinely separate
    bills of the same amount look like. The attachment sheet still lists every
    document and its own amount.
    """
    nums = [float(a) for a in amounts if a is not None]
    if not nums:
        return None
    collapsed: list[float] = []
    for a in nums:
        if not any(abs(a - c) <= tol for c in collapsed):
            collapsed.append(a)
    raw_total, collapsed_total = round(sum(nums), 2), round(sum(collapsed), 2)
    if abs(raw_total - claimed) < abs(collapsed_total - claimed):
        return raw_total
    return collapsed_total


#: Dates written into a filename by the camera or by WhatsApp - "IMG-20261216",
#: "WhatsApp Image 2026-12-19 at 8.51.28 AM". Machine-written, so they do not
#: suffer the misreadings a handwritten date does.
_FILENAME_DATE = re.compile(r"(20\d{2})[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])")


def _filename_date(filename: str) -> date | None:
    m = _FILENAME_DATE.search(filename or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _year_misread(read: date, voucher: date, window: int) -> date | None:
    """The same day and month in a year that would put the document in range.

    A handwritten "19 Dec 2026" whose 6 is closed at the top reads as 2020, and
    the voucher was disapproved for a document 2,194 days old. The day and the
    month are right; only the year is wrong, and no other year is plausible -
    so if moving the date to the voucher's year (or the one before it, for a
    tour that crosses new year) lands it inside the window, the year is the
    digit that was misread.
    """
    for year in (voucher.year, voucher.year - 1):
        if year == read.year:
            continue
        try:
            shifted = read.replace(year=year)
        except ValueError:          # 29 February in a non-leap year
            continue
        if -1 <= (voucher - shifted).days <= window:
            return shifted
    return None


def _subset_sum_matches(amounts: list[float], target: float, tol: float) -> bool:
    """Return True if any non-empty subset of amounts sums to target within tol."""
    if not amounts or len(amounts) > 15:
        return False
    sums = {0.0}
    for a in amounts:
        next_sums = set(sums)
        for s in sums:
            cand = round(s + a, 2)
            if abs(cand - target) <= tol:
                return True
            next_sums.add(cand)
        sums = next_sums
    return False


def _lookup_supporting_requirement(
    rules: ExpenseRules, expense_group: str, expense_subgroup: str
) -> SupportingRequirement | None:
    grp_norm = normalize_label(expense_group)
    # Same resolution as check D, so a head read through a typo gets the right
    # requirement rather than falling back to its group's first one.
    resolved = resolve_pair(expense_group, expense_subgroup, rules.supporting_requirements)
    if resolved is not None:
        return rules.supporting_requirements[resolved]
    return None


def validate_voucher_line(
    line: NormalizedVoucherLine,
    evidence: VoucherEvidenceBundle,
    rules: ExpenseRules,
    historical_claims: list[dict[str, Any]],
    voucher_line_count: int = 1,
) -> ValidationReport:
    """Run deterministic Desire Energy policy checks (A-H) on one line item."""

    # A. Employee Verification
    emp_issues: list[str] = []
    emp_uncertainties: list[str] = []
    if not line.employee_name.strip():
        # A blank employee name is NOT evidence of a bad voucher: iERP will not
        # accept a voucher without one, so an empty value here means the agent
        # failed to read the field. Recording that as a confirmed violation would
        # make the agent recommend rejecting a voucher because of its own blind
        # spot. It is an uncertainty, for a human to resolve.
        emp_uncertainties.append(
            "Employee name could not be read from the ERP voucher page. "
            "Verify the voucher manually; this is a retrieval gap, not a policy breach."
        )
    elif rules.strict_employee_project_master:
        matched_emp = [
            row
            for row in rules.employee_projects
            if (line.employee_id and row["employee_id"] == line.employee_id)
            or row["employee_name"].lower() == line.employee_name.lower()
        ]
        if not matched_emp:
            emp_issues.append(
                f"Employee '{line.employee_id} {line.employee_name}'.strip() not found in Employee_Project_Mapping master."
            )
        elif not any(row["active"] == "YES" for row in matched_emp):
            emp_issues.append(f"Employee '{line.employee_name}' is marked inactive in master.")

    if line.employee_team and rules.team_allowed_groups:
        team_norm = normalize_label(line.employee_team)
        grp_norm = normalize_label(line.expense_group)
        if team_norm in rules.team_allowed_groups and grp_norm not in rules.team_allowed_groups[team_norm]:
            emp_issues.append(
                f"Team '{line.employee_team}' is not permitted to claim Expense Group '{line.expense_group}' per Annexure 2."
            )

    emp_check = CategoryCheck(
        status="FAIL" if emp_issues else ("SUSPECT" if emp_uncertainties else "PASS"),
        issues=emp_issues,
        uncertainties=emp_uncertainties,
    )

    # B. Project Verification
    proj_issues: list[str] = []
    proj_uncertainties: list[str] = []
    if not line.project_name.strip():
        # Same reasoning as the employee check above: unread is not unmet.
        proj_uncertainties.append(
            "Project name could not be read from the ERP voucher page. "
            "Verify the voucher manually; this is a retrieval gap, not a policy breach."
        )
    elif rules.strict_employee_project_master and not emp_issues:
        proj_matches = [
            row
            for row in rules.employee_projects
            if (
                (line.employee_id and row["employee_id"] == line.employee_id)
                or row["employee_name"].lower() == line.employee_name.lower()
            )
            and row["project_name"].lower() == line.project_name.lower()
            and row["active"] == "YES"
        ]
        if not proj_matches:
            proj_issues.append(
                f"Employee '{line.employee_name}' is not assigned/active on project '{line.project_name}'."
            )
    proj_check = CategoryCheck(
        status="FAIL" if proj_issues else ("SUSPECT" if proj_uncertainties else "PASS"),
        issues=proj_issues,
        uncertainties=proj_uncertainties,
    )

    # C. Expense Group Verification
    grp_norm = normalize_label(line.expense_group)
    grp_issues: list[str] = []
    if not grp_norm:
        grp_issues.append("Expense Group is missing.")
    elif rules.allowed_groups:
        # Resolved, not looked up: iERP's dropdown offers "Transporation
        # Freight & Cartage", which is this head with a letter missing. Failing
        # on the spelling disapproves an ordinary voucher for a reason that has
        # nothing to do with it.
        matched = resolve_group(line.expense_group, rules.allowed_groups)
        if matched is None:
            grp_issues.append(f"Expense Group '{line.expense_group}' is not an approved company expense head.")
        else:
            grp_norm = matched
    grp_check = CategoryCheck(status="FAIL" if grp_issues else "PASS", issues=grp_issues)

    # D. Expense Subgroup Verification
    sub_norm = normalize_label(line.expense_subgroup)
    sub_issues: list[str] = []
    sub_uncertainties: list[str] = []
    if not sub_norm:
        sub_issues.append("Expense Subgroup is missing.")
    elif rules.allowed_mappings:
        # Resolved rather than looked up, because iERP's own dropdown spells
        # some heads differently from the master ("Transporation").
        resolved = resolve_pair(line.expense_group, line.expense_subgroup, rules.allowed_mappings)
        allowed_flag = rules.allowed_mappings.get(resolved) if resolved else None
        if allowed_flag is None:
            labels = {normalize_label(r.expense_group): r.expense_group
                      for r in rules.supporting_requirements.values()}
            elsewhere = sorted({labels.get(g, g) for g, sub in rules.allowed_mappings
                                if sub == sub_norm})
            if elsewhere:
                # The head exists, under another group. That is a real
                # mis-categorisation and the agent can say so.
                sub_issues.append(
                    f"Expense Subgroup '{line.expense_subgroup}' is not valid under Expense Group "
                    f"'{line.expense_group}'; the expense master lists it under "
                    f"{', '.join(repr(g) for g in elsewhere)}."
                )
            else:
                # Nothing like this head anywhere in the master. The agent
                # cannot tell a wrong choice from a master that has not caught
                # up - iERP offered this head and somebody picked it from a
                # list. Disapproving would assert a rule nobody has written.
                sub_uncertainties.append(
                    f"Expense Subgroup '{line.expense_subgroup}' is not listed under Expense Group "
                    f"'{line.expense_group}' in the expense master, and appears nowhere else in it. "
                    "The master may be out of date, or the head may be the wrong one; a reviewer "
                    "has to decide which."
                )
        elif not allowed_flag:
            sub_issues.append(
                f"Expense Subgroup '{line.expense_subgroup}' is disallowed under policy."
            )
    sub_check = CategoryCheck(
        status="FAIL" if sub_issues else ("SUSPECT" if sub_uncertainties else "PASS"),
        issues=sub_issues,
        uncertainties=sub_uncertainties,
    )

    # E. Date Verification
    date_issues: list[str] = []
    date_uncertainties: list[str] = []
    v_date = parse_flexible_date(line.voucher_date) or parse_flexible_date(line.submission_date)
    l_date = parse_flexible_date(line.line_date)

    if v_date and l_date:
        delay = (v_date - l_date).days
        if delay > rules.max_claim_delay_days:
            date_issues.append(
                f"Backdated expense delay is {delay} days (exceeds {rules.max_claim_delay_days}-day policy limit without HOD/COO/Accounts HOD email approval)."
            )
        elif delay < 0:
            date_issues.append("Line expense date is later than voucher creation date.")

    doc_dates_found = False
    for att in evidence.attachments:
        g = att.gemini_data or {}
        if att.gemini_status in {"SUCCESS", "CACHED"}:
            d_str = g.get("document_date") or g.get("transaction_date")
            d_parsed = parse_flexible_date(d_str)
            if d_parsed:
                doc_dates_found = True
                if v_date:
                    v_day = v_date.date() if isinstance(v_date, datetime) else v_date
                    d_day = d_parsed.date() if isinstance(d_parsed, datetime) else d_parsed
                    diff = (v_day - d_day).days
                    if diff < -1:
                        date_issues.append(
                            f"Document '{att.original_filename}' date ({d_str}) is after voucher date ({line.voucher_date})."
                        )
                    elif diff > rules.allowed_date_diff_days:
                        # Before failing a claim on its date, ask whether the
                        # date was read right. A handwritten year is the digit
                        # that gets misread, and the camera wrote the real one
                        # into the filename.
                        shifted = _year_misread(d_day, v_day, rules.allowed_date_diff_days)
                        from_name = _filename_date(att.original_filename)
                        if shifted is not None and from_name == shifted:
                            date_uncertainties.append(
                                f"Document '{att.original_filename}' reads as {d_str}, which would be "
                                f"{diff} days old, but the file was created on {shifted:%Y-%m-%d} and the "
                                "day and month match - the year looks misread, most likely handwritten. "
                                "Treated as in date."
                            )
                        elif shifted is not None:
                            date_uncertainties.append(
                                f"Document '{att.original_filename}' date ({d_str}) is {diff} days older than "
                                f"the voucher date, but the same day and month in {shifted.year} would be in "
                                "date. A handwritten year may have been misread; a reviewer has to look."
                            )
                        else:
                            date_issues.append(
                                f"Document '{att.original_filename}' date ({d_str}) is {diff} days older than voucher date (max {rules.allowed_date_diff_days} days)."
                            )

    if evidence.attachments and not doc_dates_found and any(
        att.gemini_status in {"SUCCESS", "CACHED"} for att in evidence.attachments
    ):
        date_uncertainties.append("Supporting document date could not be extracted for date cross-check.")

    date_check = CategoryCheck(
        status="FAIL" if date_issues else ("SUSPECT" if date_uncertainties else "PASS"),
        issues=date_issues,
        uncertainties=date_uncertainties,
    )

    # F. Amount Verification
    amt_issues: list[str] = []
    amt_uncertainties: list[str] = []

    if line.amount_including_tax > rules.max_voucher_amount:
        amt_issues.append(
            f"Line amount INR {line.amount_including_tax:,.2f} exceeds maximum Cash Voucher limit of INR {rules.max_voucher_amount:,.2f}."
        )
    if line.voucher_total_amount > rules.max_voucher_amount:
        amt_issues.append(
            f"Total voucher amount INR {line.voucher_total_amount:,.2f} exceeds maximum Cash Voucher limit of INR {rules.max_voucher_amount:,.2f}."
        )

    # Basis selection: default ERP Amount Including Tax (Amt) unless configured to AmtBeforeGST
    if "before gst" in rules.amount_comparison_basis.lower():
        claimed_amt = line.amt_before_gst
    else:
        claimed_amt = line.amount_including_tax

    line_req = _lookup_supporting_requirement(rules, line.expense_group, line.expense_subgroup)
    no_exemptions = bool(getattr(line_req, "no_exemptions", False))
    scoped_atts, scoped_mode = _select_line_attachments(line, evidence, voucher_line_count)

    # Check cash > 2000 rule & GST invoice requirement
    gst_claimed = (line.cgst_amt + line.sgst_amt + line.igst_amt) > 0
    extracted_amounts: list[float] = []
    bill_amounts: list[float] = []
    pay_amounts: list[float] = []
    has_valid_gst_invoice = False

    for att in scoped_atts:
        g = att.gemini_data or {}
        if att.gemini_status not in {"SUCCESS", "CACHED"}:
            continue
        pm = (g.get("payment_method") or "").strip().lower()
        if pm == "cash" and line.amount_including_tax > rules.max_cash_payment:
            amt_issues.append(
                f"Cash payment over INR {rules.max_cash_payment:,.0f} is prohibited by policy (payment method shown: Cash)."
            )
        if g.get("extracted_amount") is not None:
            val = float(g["extracted_amount"])
            extracted_amounts.append(val)
            if _att_is_bill(att, allow_req_ticks=no_exemptions):
                bill_amounts.append(val)
            if _att_is_payment(att, allow_req_ticks=no_exemptions):
                pay_amounts.append(val)
        if g.get("gstin_supplier") and (g.get("gst_amount") or g.get("cgst_amount") or g.get("igst_amount")):
            has_valid_gst_invoice = True
            # Tour vouchers claim no GST, so a restaurant or hotel B2C bill without
            # the company GSTN is normal there and not worth a manual review.
            if not g.get("gstin_buyer") and (gst_claimed or getattr(line, "voucher_kind", "") != "Tour Expense"):
                amt_uncertainties.append(
                    f"GST invoice '{att.original_filename}' does not clearly show Desire Energy company GSTN."
                )

    if gst_claimed and evidence.attachments and any(
        att.gemini_status in {"SUCCESS", "CACHED"} for att in evidence.attachments
    ):
        if not has_valid_gst_invoice:
            amt_issues.append(
                "ERP voucher claims GST component, but no valid GST tax invoice with supplier GSTIN was verified."
            )

    # An allowance line - DA, per-km - carries no documents, so there is no
    # document amount to check against. A check-point line carries one of
    # several, which is not the same thing: its amount must still be checked,
    # or every fare and food line would stop being compared to its bill.
    allowance_only = (
        line_req is not None
        and not line_req.bill_required
        and not line_req.payment_proof_required
        and not getattr(line_req, "any_one_of", False)
    )
    if (
        not allowance_only
        and evidence.attachments
        and any(att.gemini_status in {"SUCCESS", "CACHED"} for att in evidence.attachments)
    ):
        if scoped_mode and not scoped_atts:
            amt_issues.append(
                f"Amount mismatch: ERP claimed INR {claimed_amt:,.2f} for {line.expense_subgroup}, "
                "but no supporting document matching this expense type was found."
            )
        elif not extracted_amounts:
            amt_uncertainties.append("Supporting document amount could not be extracted.")
        else:
            tol = rules.rounding_tolerance
            deduped_amounts = _deduped_bill_and_pay_amounts(bill_amounts, pay_amounts, extracted_amounts, tol)
            matches_line = any(abs(a - claimed_amt) <= tol for a in extracted_amounts)
            matches_sum_bills = bool(bill_amounts) and abs(sum(bill_amounts) - claimed_amt) <= tol
            matches_sum_pays = bool(pay_amounts) and abs(sum(pay_amounts) - claimed_amt) <= tol
            matches_sum_deduped = abs(sum(deduped_amounts) - claimed_amt) <= tol
            # A claim may be paid in pieces - 3,000 by UPI and 2,000 by cash
            # voucher against a 5,000 claim - so a subset of one side adding up
            # to the claim settles the amount.
            matches_subset = (
                (voucher_line_count > 1 and _subset_sum_matches(deduped_amounts, claimed_amt, tol))
                or (bool(bill_amounts) and _subset_sum_matches(bill_amounts, claimed_amt, tol))
                or (bool(pay_amounts) and _subset_sum_matches(pay_amounts, claimed_amt, tol))
            )
            matches_voucher_total = voucher_line_count > 1 and (
                any(abs(a - line.voucher_total_amount) <= tol for a in extracted_amounts)
                or abs(sum(deduped_amounts) - line.voucher_total_amount) <= tol
                or abs(sum(extracted_amounts) - line.voucher_total_amount) <= tol
            )
            if not (
                matches_line
                or matches_sum_bills
                or matches_sum_pays
                or matches_sum_deduped
                or matches_subset
                or matches_voucher_total
            ):
                amt_issues.append(
                    f"Amount mismatch: ERP claimed INR {claimed_amt:,.2f} (voucher total INR {line.voucher_total_amount:,.2f}) vs extracted document amount(s) {extracted_amounts}."
                )

    amt_check = CategoryCheck(
        status="FAIL" if amt_issues else ("SUSPECT" if amt_uncertainties else "PASS"),
        issues=amt_issues,
        uncertainties=amt_uncertainties,
    )

    # G. Supporting Document Verification
    doc_issues: list[str] = []
    doc_uncertainties: list[str] = []
    # Exceptions that carried the claim. Notes never change the status; they
    # are how the report shows which rule approved a voucher that would
    # otherwise have failed for a missing document.
    doc_notes: list[str] = []
    req = line_req
    mandatory = req.mandatory if req is not None else True
    bill_required = req.bill_required if req is not None else True
    pay_required = req.payment_proof_required if req is not None else (line.amount_including_tax > rules.max_cash_payment)
    # The tour check points approve several lines "on the basis of" a choice -
    # "Ticket / UPI", "Cash voucher / UPI". One of them settles the claim, so
    # neither a bill nor a payment proof is demanded on its own; what is
    # demanded is that something readable is attached.
    any_one_of = bool(getattr(req, "any_one_of", False))


    # iERP's Voucher Category decides whether a tour claim is supposed to carry
    # documents at all. DPMS and O&M vouchers are raised from system data and
    # paid on distance, and a Manual voucher for travel inside Jaipur has no
    # ticket to show. Demanding one would report a missing document that was
    # never meant to exist, so the requirement is lifted - and the reason is
    # recorded, so the report shows why nothing was asked for. The amount is
    # still checked against the per-km rate; only the paperwork is waived.
    # A head the master does not list: the requirement is unknown, not "all of
    # them". Reporting a missing mandatory document would be inventing the
    # requirement that the voucher is then failed against.
    head_unlisted = bool(rules.supporting_requirements) and line_req is None
    if head_unlisted:
        mandatory = bill_required = pay_required = False
        doc_uncertainties.append(
            f"The expense master lists no supporting document rule for "
            f"{line.expense_group} / {line.expense_subgroup}, so what this claim needs "
            "could not be checked."
        )

    # Accounts' rule on how many proofs a cash claim needs, by size. At or
    # under the cash limit any ONE of a UPI, a cash voucher, an invoice or a
    # bill settles it; above the limit the claim needs BOTH a payment and a
    # bill, however the employee splits the amount between them. It applies to
    # cash payment vouchers; tour claims are governed by TADA, and a head the
    # master does not list is still not checked against an invented rule.
    size_rule = (
        line.voucher_kind != "Tour Expense"
        and not no_exemptions
        and not head_unlisted
        and mandatory
    )
    small_claim = size_rule and line.amount_including_tax <= rules.max_cash_payment
    large_claim = size_rule and line.amount_including_tax > rules.max_cash_payment
    if small_claim:
        # Either side will do, so neither is demanded on its own.
        bill_required = pay_required = False
        any_one_of = True
    elif large_claim:
        bill_required = pay_required = True

    doc_waiver = ""
    if line.voucher_kind == "Tour Expense":
        from modules.tada_rules import supporting_waiver

        waived, doc_waiver = supporting_waiver(
            line.tour.get("voucher_category"),
            line.tour.get("from_place"),
            line.tour.get("to_place"),
            line.tour.get("tour_voucher_type"),
        )
        if waived:
            mandatory = bill_required = pay_required = False

    if not evidence.attachments:
        if mandatory:
            req_desc = req.required_document_type if req else "supporting invoice/receipt"
            doc_issues.append(f"Missing mandatory supporting document(s): {req_desc}.")
        elif not doc_waiver and (req is None or req.required_document_type):
            doc_uncertainties.append("No supporting document attached (optional under configured policy).")
        elif not doc_waiver and req is not None and req.document_unspecified():
            # The expense master lists this head but names no document for it.
            # Approving on that basis would pass a voucher with no evidence at
            # all because nobody wrote the requirement down; refusing it would
            # punish a claim for the same gap. Neither is the agent's call.
            doc_uncertainties.append(
                f"The expense master names no supporting document for "
                f"{line.expense_group} / {line.expense_subgroup}, and nothing is attached. "
                "A reviewer has to decide what this claim needs."
            )
    elif scoped_mode and not scoped_atts:
        if mandatory and (bill_required or pay_required or any_one_of):
            req_desc = req.required_document_type if req else "supporting invoice/receipt"
            doc_issues.append(
                f"No bill / ticket found for this {line.expense_subgroup.lower()} claim "
                f"(TA/DA Policy: {req_desc})."
            )
    else:
        for err in evidence.technical_errors:
            doc_uncertainties.append(f"Document processing issue: {err}")

        any_readable_ai = False
        present_kinds: set[str] = set()
        has_bill = False
        has_payment_proof = False
        has_proper_sealed_invoice_le_5000 = False
        has_self_decl_le_500 = False
        merchant_identified = False
        unclear_upi_ref = False
        satisfied_components: set[str] = set()
        ai_read_ok = 0

        for att in scoped_atts:
            if not att.is_supported or not att.is_readable:
                doc_uncertainties.append(
                    f"Supporting document '{att.original_filename}' is unreadable or unsupported."
                )
                continue

            if att.gemini_status in {"DISABLED", "ERROR"}:
                doc_uncertainties.append(
                    f"AI extraction unavailable for '{att.original_filename}': {att.error_message}"
                )
                continue

            g = att.gemini_data or {}
            readability = g.get("readability", "Partially Readable")
            conf = float(g.get("extraction_confidence", 0.0) or 0.0)
            if readability == "Unreadable" or conf < 0.45:
                doc_uncertainties.append(
                    f"Supporting document '{att.original_filename}' is {readability.lower()} (confidence={conf:.2f})."
                )
            else:
                any_readable_ai = True

            doc_type = g.get("document_type") or ""
            if _is_bill_or_invoice_doc(doc_type):
                has_bill = True
                if (
                    not no_exemptions
                    and line.amount_including_tax <= rules.invoice_without_payment_proof_max
                    and (g.get("has_seal_or_signature") or g.get("is_e_invoice"))
                ):
                    has_proper_sealed_invoice_le_5000 = True

            if _is_payment_proof_doc(att):
                has_payment_proof = True
                if not (g.get("transaction_reference") or "").strip():
                    unclear_upi_ref = True

            if (
                not no_exemptions
                and _is_self_declaration_doc(att)
                and line.amount_including_tax <= rules.self_declaration_max
            ):
                has_self_decl_le_500 = True

            if (g.get("merchant_name") or "").strip() or (g.get("upi_id_or_payee") or "").strip():
                merchant_identified = True

            for u in g.get("uncertainties") or []:
                doc_uncertainties.append(f"{att.original_filename}: {u}")

            # Gemini's judgement calls below are never treated as evidenced breaches:
            # they raise SUSPECT for a human, never DISAPPROVE (spec section 1.3).
            for sign in g.get("tampering_indicators") or []:
                doc_uncertainties.append(f"{att.original_filename}: possible alteration - {sign}")
            if g.get("relevance_to_claim") == "Not Relevant":
                note = g.get("relevance_note") or "does not appear to relate to the claimed expense"
                doc_uncertainties.append(f"{att.original_filename}: {note}")
            for comp in g.get("satisfies_requirements") or []:
                satisfied_components.add(normalize_label(comp))
            present_kinds |= _document_kinds(att)
            ai_read_ok += 1

        if no_exemptions and satisfied_components:
            # Tour lines: TADA asks for "proof of online booking and payment", which an
            # app ride receipt (Uber/Ola) is, even though it is neither a GST invoice
            # nor a UPI screenshot. Gemini's per-requirement ticks count as evidence.
            ticks = " ".join(satisfied_components)
            if any(w in ticks for w in ("invoice", "ticket", "bill", "receipt", "booking", "voucher")):
                has_bill = True
            if "payment proof" in ticks or "upi" in ticks:
                has_payment_proof = True

        if any_readable_ai:
            # Three heads name no document in the requirement column and put
            # them all under the exception instead. For those the exception is
            # the requirement, so it has to be met rather than merely
            # consulted when something else is missing.
            if mandatory and req is not None and not (req.required_document_type or "").strip():
                from modules.master_rules import parse_exceptions

                only_rule = parse_exceptions(getattr(req, "additional_instructions", "") or "")
                applicable = [e for e in only_rule if e.applies_to_amount(line.amount_including_tax)]
                if applicable and not any(e.satisfied_by(present_kinds) for e in applicable):
                    doc_issues.append(
                        f"The expense master asks for {applicable[0].text} - not found among the "
                        f"supporting documents."
                    )

            if bill_required and not has_bill and not has_self_decl_le_500:
                bill_exc = None if no_exemptions else _exception_that_covers(
                    req, line.amount_including_tax, present_kinds, "invoice")
                if has_payment_proof and not pay_required:
                    pass
                elif bill_exc is not None:
                    doc_notes.append(
                        f"No invoice, but the expense master's exception covers it: \"{bill_exc.text}\""
                    )
                elif no_exemptions:
                    doc_issues.append(
                        f"No bill / ticket found for this {line.expense_subgroup.lower()} claim "
                        f"(TA/DA Policy: {req.required_document_type if req else 'bill'})."
                    )
                else:
                    doc_issues.append(
                        f"Missing mandatory bill/invoice (or complete self-declaration for <= INR {rules.self_declaration_max:,.0f})."
                    )

            # Policy exception: proper sealed/signed invoice (or e-Invoice) <= INR 5,000 exempts UPI/payment slip
            effective_pay_required = pay_required and not has_proper_sealed_invoice_le_5000 and not has_self_decl_le_500
            if line.amount_including_tax > rules.max_cash_payment and not has_proper_sealed_invoice_le_5000:
                effective_pay_required = True
            if no_exemptions:
                # Tour lines (TADA 6b): payment proof exactly where the policy asks
                # for it - always for bills, never for allowances like DA or per-km.
                effective_pay_required = pay_required

            pay_exc = None if no_exemptions else _exception_that_covers(
                req, line.amount_including_tax, present_kinds, "upi")
            if effective_pay_required and not has_payment_proof and pay_exc is not None:
                # The master says in as many words what to approve on when the
                # payment proof is not there. Reporting it missing anyway is
                # the agent overruling the rule it was given.
                doc_notes.append(
                    f"No payment proof, but the expense master's exception covers it: \"{pay_exc.text}\""
                )
            elif effective_pay_required and not has_payment_proof:
                doc_issues.append(
                    "Missing payment proof: TA/DA Policy 6b makes payment proof mandatory for every tour bill."
                    if no_exemptions
                    else "Missing mandatory digital payment proof / UPI screenshot (payment > INR 2,000 or required by Annexure 1 without sealed invoice <= INR 5,000)."
                )

            # A check-point line is settled by any one of the documents it
            # names. Something readable is attached but none of them is, so
            # the claim rests on nothing the policy accepts.
            if any_one_of and not (has_bill or has_payment_proof or has_self_decl_le_500):
                if small_claim:
                    # A cash voucher signed by the project manager is one of
                    # the four, and it is neither a bill nor a payment proof -
                    # so the question is which kinds are here, not which of
                    # the two deterministic flags happened to be set.
                    if not (present_kinds & {"invoice", "upi", "cash_voucher"}):
                        doc_issues.append(
                            f"Nothing among the supporting documents settles this INR "
                            f"{line.amount_including_tax:,.2f} claim: at or under INR "
                            f"{rules.max_cash_payment:,.0f} any one of a UPI, a cash voucher, an "
                            "invoice or a bill would do, and none is attached."
                        )
                else:
                    doc_issues.append(
                        f"Nothing among the supporting documents settles this {line.expense_subgroup.lower()} claim "
                        f"(TA/DA Policy: {req.required_document_type if req else 'see policy'} - any one of these)."
                    )

            # Above the cash limit both halves are required, and each has to
            # account for the whole claim. How the employee splits the payment
            # across UPI screenshots or cash vouchers is their business - two
            # UPIs of 3,000 and 2,000 settle a 5,000 claim - but a 5,000
            # payment still needs 5,000 of bills behind it.
            # Likewise above the limit: a signed cash voucher is the bill
            # half for a spend that has no invoice to give.
            if large_claim and not has_bill and "cash_voucher" in present_kinds:
                has_bill = True
            if large_claim and has_bill and has_payment_proof:
                tol = rules.rounding_tolerance
                for side, amounts in (("bill", bill_amounts), ("payment proof", pay_amounts)):
                    if not amounts:
                        continue
                    covered = sum(amounts)
                    if (
                        covered < claimed_amt - tol
                        and not any(abs(a - claimed_amt) <= tol for a in amounts)
                        and not _subset_sum_matches(amounts, claimed_amt, tol)
                    ):
                        doc_issues.append(
                            f"The {side}(s) attached account for INR {covered:,.2f} of the INR "
                            f"{claimed_amt:,.2f} claimed. Above INR {rules.max_cash_payment:,.0f} the "
                            "whole amount needs both a payment proof and a bill behind it."
                        )

            # O&M projects are paid against work done on site, so the photo is
            # what ties the spend to the site. It is asked for on every head
            # there, not only the ones whose master row happens to name it.
            if (
                line.voucher_kind != "Tour Expense"
                and re.match(r"\s*o\s*&?\s*m\b", line.project_name or "", re.I)
                and "gps_photo" not in present_kinds
            ):
                doc_issues.append(
                    f"No GPS photo attached. Project '{line.project_name}' is an O&M project, "
                    "where a GPS photo is required on every claim."
                )

            if not merchant_identified:
                doc_uncertainties.append("Vendor / merchant or payee name could not be identified on supporting evidence.")
            if unclear_upi_ref:
                doc_uncertainties.append("UPI/payment proof attached but transaction reference number is unclear or missing.")

        # Annexure 1 component coverage, as judged by Gemini document by document.
        # Payment proof is left to the deterministic rule above, which knows the
        # sealed-invoice <= INR 5,000 exemption; bills are skipped when a valid
        # self-declaration <= INR 500 stands in for them.
        if ai_read_ok:
            unread = len(scoped_atts) - ai_read_ok
            for comp in requirement_components(req, line.amount_including_tax):
                low = comp.lower()
                if low.strip() == "payment proof":
                    continue
                if has_self_decl_le_500 and any(t in low for t in ("invoice", "bill", "receipt", "cash voucher")):
                    continue
                # "Ticket / UPI" is one requirement met by either document.
                # Gemini is told to copy the requirement string, but a reader
                # that ticks the alternative it actually saw has still met it,
                # and holding out for the exact phrasing would report a gap
                # where none exists.
                alternatives = [normalize_label(a) for a in comp.split("/") if a.strip()]
                if normalize_label(comp) in satisfied_components:
                    continue
                if len(alternatives) > 1 and any(
                    a in satisfied_components
                    or any(a and (a in tick or tick in a) for tick in satisfied_components)
                    for a in alternatives
                ):
                    continue
                where = (
                    f"the {ai_read_ok} supporting document(s) Gemini could read"
                    + (f" ({unread} could not be read)" if unread else "")
                )
                doc_uncertainties.append(
                    f"Annexure 1 requires '{comp}' for {line.expense_group} / {line.expense_subgroup}; "
                    f"not identified among {where}."
                )

    if doc_waiver:
        # Nothing was required, so nothing can be missing. Whatever the document
        # scan had to say is kept as a note rather than thrown away: a reviewer
        # can still see it, but it cannot fail a voucher for lacking paperwork
        # the policy never asked for.
        doc_check = CategoryCheck(
            status="PASS", issues=[], uncertainties=[],
            notes=[doc_waiver, *doc_notes, *doc_issues, *doc_uncertainties],
        )
    else:
        doc_check = CategoryCheck(
            status="FAIL" if doc_issues else ("SUSPECT" if doc_uncertainties else "PASS"),
            issues=doc_issues,
            uncertainties=doc_uncertainties,
            notes=doc_notes,
        )

    # H. Duplicate Verification
    dup_res = check_duplicates(
        line=line,
        evidence=evidence,
        historical_claims=historical_claims,
        rounding_tolerance=rules.rounding_tolerance,
    )
    dup_check = CategoryCheck(
        status="FAIL" if dup_res.status == "CONFIRMED_DUPLICATE" else ("SUSPECT" if dup_res.status == "POTENTIAL_DUPLICATE" else "PASS"),
        issues=dup_res.issues,
        uncertainties=dup_res.uncertainties,
    )

    return ValidationReport(
        employee_verification=emp_check,
        project_verification=proj_check,
        expense_group_verification=grp_check,
        expense_subgroup_verification=sub_check,
        date_verification=date_check,
        amount_verification=amt_check,
        supporting_doc_verification=doc_check,
        duplicate_verification=dup_check,
        tada_verification=check_tada(line, getattr(rules, "tada", None)),
    )

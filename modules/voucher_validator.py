"""Deterministic company policy validation engine for Desire Energy vouchers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from modules.ai_verifier import AnalyzedAttachment, VoucherEvidenceBundle
from modules.data_processor import NormalizedVoucherLine
from modules.duplicate_detector import check_duplicates
from modules.master_rules import (
    ExpenseRules,
    SupportingRequirement,
    normalize_label,
    requirement_components,
)


@dataclass
class CategoryCheck:
    """Validation result for a single category (A-H)."""

    status: str  # PASS, FAIL, SUSPECT
    issues: list[str] = field(default_factory=list)
    uncertainties: list[str] = field(default_factory=list)


@dataclass
class ValidationReport:
    """All 8 deterministic validation category results for one voucher line item."""

    employee_verification: CategoryCheck
    project_verification: CategoryCheck
    expense_group_verification: CategoryCheck
    expense_subgroup_verification: CategoryCheck
    date_verification: CategoryCheck
    amount_verification: CategoryCheck
    supporting_doc_verification: CategoryCheck
    duplicate_verification: CategoryCheck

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
    if pm in {"upi", "bank transfer", "neft", "rtgs", "imps", "card", "credit card", "debit card"} and ref:
        return True
    return False


def _is_self_declaration_doc(att: AnalyzedAttachment) -> bool:
    g = att.gemini_data or {}
    dt = (g.get("document_type") or "").lower()
    return bool(g.get("has_self_declaration_details")) or "self declaration" in dt or "cash voucher" in dt


def _lookup_supporting_requirement(
    rules: ExpenseRules, expense_group: str, expense_subgroup: str
) -> SupportingRequirement | None:
    grp_norm = normalize_label(expense_group)
    sub_norm = normalize_label(expense_subgroup)
    if (grp_norm, sub_norm) in rules.supporting_requirements:
        return rules.supporting_requirements[(grp_norm, sub_norm)]
    for (g, _s), req in rules.supporting_requirements.items():
        if g == grp_norm:
            return req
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
    elif rules.allowed_groups and grp_norm not in rules.allowed_groups:
        grp_issues.append(f"Expense Group '{line.expense_group}' is not an approved company expense head.")
    grp_check = CategoryCheck(status="FAIL" if grp_issues else "PASS", issues=grp_issues)

    # D. Expense Subgroup Verification
    sub_norm = normalize_label(line.expense_subgroup)
    sub_issues: list[str] = []
    if not sub_norm:
        sub_issues.append("Expense Subgroup is missing.")
    elif rules.allowed_mappings:
        allowed_flag = rules.allowed_mappings.get((grp_norm, sub_norm))
        if allowed_flag is None:
            sub_issues.append(
                f"Expense Subgroup '{line.expense_subgroup}' is not valid under Expense Group '{line.expense_group}'."
            )
        elif not allowed_flag:
            sub_issues.append(
                f"Expense Subgroup '{line.expense_subgroup}' is disallowed under policy."
            )
    sub_check = CategoryCheck(status="FAIL" if sub_issues else "PASS", issues=sub_issues)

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
                    diff = (v_date - d_parsed).days
                    if diff < -1:
                        date_issues.append(
                            f"Document '{att.original_filename}' date ({d_str}) is after voucher date ({line.voucher_date})."
                        )
                    elif diff > rules.allowed_date_diff_days:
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

    # Check cash > 2000 rule & GST invoice requirement
    gst_claimed = (line.cgst_amt + line.sgst_amt + line.igst_amt) > 0
    extracted_amounts: list[float] = []
    has_valid_gst_invoice = False

    for att in evidence.attachments:
        g = att.gemini_data or {}
        if att.gemini_status not in {"SUCCESS", "CACHED"}:
            continue
        pm = (g.get("payment_method") or "").strip().lower()
        if pm == "cash" and line.amount_including_tax > rules.max_cash_payment:
            amt_issues.append(
                f"Cash payment over INR {rules.max_cash_payment:,.0f} is prohibited by policy (payment method shown: Cash)."
            )
        if g.get("extracted_amount") is not None:
            extracted_amounts.append(float(g["extracted_amount"]))
        if g.get("gstin_supplier") and (g.get("gst_amount") or g.get("cgst_amount") or g.get("igst_amount")):
            has_valid_gst_invoice = True
            if not g.get("gstin_buyer"):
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

    if evidence.attachments and any(att.gemini_status in {"SUCCESS", "CACHED"} for att in evidence.attachments):
        if not extracted_amounts:
            amt_uncertainties.append("Supporting document amount could not be extracted.")
        else:
            # For single-line vouchers, compare against line claimed_amt; for multi-line, allow either line match or voucher total match
            tol = rules.rounding_tolerance
            matches_line = any(abs(a - claimed_amt) <= tol for a in extracted_amounts)
            matches_sum_of_docs = abs(sum(extracted_amounts) - claimed_amt) <= tol
            matches_voucher_total = voucher_line_count > 1 and (
                any(abs(a - line.voucher_total_amount) <= tol for a in extracted_amounts)
                or abs(sum(extracted_amounts) - line.voucher_total_amount) <= tol
            )
            if not (matches_line or matches_sum_of_docs or matches_voucher_total):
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
    req = _lookup_supporting_requirement(rules, line.expense_group, line.expense_subgroup)
    mandatory = req.mandatory if req is not None else True
    bill_required = req.bill_required if req is not None else True
    pay_required = req.payment_proof_required if req is not None else (line.amount_including_tax > rules.max_cash_payment)

    if not evidence.attachments:
        if mandatory:
            req_desc = req.required_document_type if req else "supporting invoice/receipt"
            doc_issues.append(f"Missing mandatory supporting document(s): {req_desc}.")
        else:
            doc_uncertainties.append("No supporting document attached (optional under configured policy).")
    else:
        for err in evidence.technical_errors:
            doc_uncertainties.append(f"Document processing issue: {err}")

        any_readable_ai = False
        has_bill = False
        has_payment_proof = False
        has_proper_sealed_invoice_le_5000 = False
        has_self_decl_le_500 = False
        merchant_identified = False
        unclear_upi_ref = False
        satisfied_components: set[str] = set()
        ai_read_ok = 0

        for att in evidence.attachments:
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
                    line.amount_including_tax <= rules.invoice_without_payment_proof_max
                    and (g.get("has_seal_or_signature") or g.get("is_e_invoice"))
                ):
                    has_proper_sealed_invoice_le_5000 = True

            if _is_payment_proof_doc(att):
                has_payment_proof = True
                if not (g.get("transaction_reference") or "").strip():
                    unclear_upi_ref = True

            if _is_self_declaration_doc(att) and line.amount_including_tax <= rules.self_declaration_max:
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
            ai_read_ok += 1

        if any_readable_ai:
            if bill_required and not has_bill and not has_self_decl_le_500:
                if has_payment_proof and not pay_required:
                    pass
                else:
                    doc_issues.append(
                        f"Missing mandatory bill/invoice (or complete self-declaration for <= INR {rules.self_declaration_max:,.0f})."
                    )

            # Policy exception: proper sealed/signed invoice (or e-Invoice) <= INR 5,000 exempts UPI/payment slip
            effective_pay_required = pay_required and not has_proper_sealed_invoice_le_5000 and not has_self_decl_le_500
            if line.amount_including_tax > rules.max_cash_payment and not has_proper_sealed_invoice_le_5000:
                effective_pay_required = True

            if effective_pay_required and not has_payment_proof:
                doc_issues.append(
                    "Missing mandatory digital payment proof / UPI screenshot (payment > INR 2,000 or required by Annexure 1 without sealed invoice <= INR 5,000)."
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
            unread = len(evidence.attachments) - ai_read_ok
            for comp in requirement_components(req, line.amount_including_tax):
                low = comp.lower()
                if low.strip() == "payment proof":
                    continue
                if has_self_decl_le_500 and any(t in low for t in ("invoice", "bill", "receipt", "cash voucher")):
                    continue
                if normalize_label(comp) in satisfied_components:
                    continue
                where = (
                    f"the {ai_read_ok} supporting document(s) Gemini could read"
                    + (f" ({unread} could not be read)" if unread else "")
                )
                doc_uncertainties.append(
                    f"Annexure 1 requires '{comp}' for {line.expense_group} / {line.expense_subgroup}; "
                    f"not identified among {where}."
                )

    doc_check = CategoryCheck(
        status="FAIL" if doc_issues else ("SUSPECT" if doc_uncertainties else "PASS"),
        issues=doc_issues,
        uncertainties=doc_uncertainties,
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
    )

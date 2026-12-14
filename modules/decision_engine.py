"""Final APPROVE / DISAPPROVE / SUSPECT decision engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from modules.voucher_validator import ValidationReport

DecisionType = Literal["APPROVE", "DISAPPROVE", "SUSPECT"]


@dataclass
class DecisionOutcome:
    """Final auditable verification recommendation for one voucher line item."""

    final_decision: DecisionType
    overall_validation_status: str
    decision_reason: str
    detected_issues: list[str] = field(default_factory=list)
    uncertainties: list[str] = field(default_factory=list)
    required_action: str = ""


def decide_voucher_line(report: ValidationReport) -> DecisionOutcome:
    """Compute final decision with violation-precedence rule.

    Rules:
    - Confirmed policy violations (FAIL) ALWAYS result in DISAPPROVE, even when
      uncertainties (SUSPECT) also exist; all issues and uncertainties are preserved.
    - If no FAIL exists and any check is SUSPECT, recommend SUSPECT.
    - Only when every check passes with zero issues/uncertainties, recommend APPROVE.
    """
    checks = report.all_checks()

    all_issues: list[str] = []
    all_uncertainties: list[str] = []
    failed_categories: list[str] = []
    suspect_categories: list[str] = []

    all_notes: list[str] = []

    for name, check in checks.items():
        all_issues.extend(check.issues)
        all_uncertainties.extend(check.uncertainties)
        all_notes.extend(getattr(check, "notes", []))
        if check.status == "FAIL":
            failed_categories.append(name)
        elif check.status == "SUSPECT":
            suspect_categories.append(name)

    if failed_categories or all_issues:
        reason = "; ".join(all_issues) if all_issues else f"Failed checks: {', '.join(failed_categories)}"
        return DecisionOutcome(
            final_decision="DISAPPROVE",
            overall_validation_status="FAILED",
            decision_reason=reason,
            detected_issues=all_issues,
            uncertainties=all_uncertainties,
            required_action="Reject / return voucher to employee for correction or missing mandatory compliance.",
        )

    if suspect_categories or all_uncertainties:
        reason = "; ".join(all_uncertainties) if all_uncertainties else f"Uncertain checks: {', '.join(suspect_categories)}"
        return DecisionOutcome(
            final_decision="SUSPECT",
            overall_validation_status="NEEDS_REVIEW",
            decision_reason=reason,
            detected_issues=[],
            uncertainties=all_uncertainties,
            required_action="Manual Finance review required to verify document legibility, details, or potential duplicate.",
        )

    # An approval that waived a requirement must say so. "Documents are clear"
    # would be misleading on a voucher where no document was ever asked for.
    passed = ("All applicable Desire Energy policy checks passed and supporting "
              "documents are clear.")
    return DecisionOutcome(
        final_decision="APPROVE",
        overall_validation_status="PASSED",
        decision_reason="; ".join(all_notes) if all_notes else passed,
        detected_issues=[],
        uncertainties=[],
        required_action="Ready for Finance approval in Desire iERP (recommendation-only mode).",
    )
